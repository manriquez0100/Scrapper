"""Offline evidence and failure tests. No Selenium session or network."""
import io
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch, MagicMock
from PIL import Image
from selenium.webdriver.common.keys import Keys
import arepo_transport as transport
from scrappers.meta_inbox import DEFAULT_URL, parse_conversation


QUOTE='Libro de prueba $499\n'+transport.arepo_evidence.STORE+'1234/'
PUBLIC='https://www.facebook.com/permalink.php?id=100064161546206&story_fbid=123&comment_id=42'
PHOTO='https://pictures.abebooks.com/inventory/42.jpg'


def bubble(mid='mid.new',role='assistant',text=QUOTE):
    css={'assistant':'xg32yw2','user':'xogfrqt'}[role]
    return f'<section data-message-id="{mid}"><div dir="auto" class="{css}">{text}</div></section>'


def chat(extra='',name='Ana'):
    return (f'<section><h3>{name}</h3><a>Ver perfil</a></section>'
            '<section role="region" aria-label="Message list">'
            +bubble('mid.request','user','Busco Libro de prueba')+extra+'</section>')


def comment(mid='',sender='Los Libros de la Buena Memoria',body=QUOTE):
    link=PUBLIC+('&reply_comment_id='+mid if mid else '')
    author=sender+' · Autor' if mid else 'Ana ·'
    return f'<div role="article">{author} <a href="{link}">hoy</a> {body}</div>'


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.reader=SimpleNamespace(stop_event=threading.Event(),excluded_ids=set())
        self.guard=self.enterContext(patch.object(transport.meta_turns,'guard'))
        self.driver=Mock(current_url=DEFAULT_URL,page_source=chat())
        self.snap=parse_conversation(chat(),DEFAULT_URL)
        self.editor=Mock()
        self.editor.get_attribute.return_value=''
        self.driver.find_elements.return_value=[self.editor]
        self.preview=0
        def script(js,*args):
            if 'DataTransfer' in js:
                self.preview=1
                return True
            if 'files.length' in js:
                return self.preview
            if 'activeElement' in js:
                return True
            raise AssertionError('unexpected script')
        self.driver.execute_script.side_effect=script
        def fill(cmd,args):
            self.assertEqual(cmd,'Input.insertText')
            self.editor.get_attribute.return_value=args['text']
        self.driver.execute_cdp_cmd.side_effect=fill
        self.editor.send_keys.side_effect=lambda key:setattr(self.driver,'page_source',chat(bubble()))
        self.permit=Mock(return_value=True)

    def send(self):
        return transport.send_text(self.driver,self.reader,self.snap,QUOTE,self.permit)

    def test_text_once(self):
        receipt=self.send()
        self.assertEqual(receipt['messages'][-1]['id'],'mid.new')
        self.permit.assert_called_once_with()
        self.editor.send_keys.assert_called_once_with(Keys.ENTER)
        self.driver.get.assert_not_called()

    @unittest.skipUnless(shutil.which('node'),'Node is needed to test the composer script')
    def test_page_icon_is_not_a_pending_attachment(self):
        transport._preview(self.driver,self.editor)
        script=self.driver.execute_script.call_args.args[0]
        fixture="""
            const document={body:{}}, getComputedStyle=i=>({borderRadius:i.radius});
            const field={}, form=field.parentElement={
                matches:()=>true, querySelector:()=>null,
                querySelectorAll(q){return q.startsWith('img[')?imgs:q.includes('contenteditable')?[field]:[]}
            };
            const avatar={src:'https://scontent.cdn.fbcdn.net/v/t39.30808-1/page.jpg',radius:'50%',
                getBoundingClientRect:()=>({width:46,height:46}),getAttribute:()=>'',complete:true,
                naturalWidth:100,parentElement:{},nextElementSibling:{contains:f=>f===field}};
            avatar.parentElement.firstElementChild=avatar;
            const photo={...avatar,src:'blob:example',nextElementSibling:null};
            const check=function(){""" + script + """};
            let imgs=[avatar];
            if(check(field)!==0)throw Error('Avatar counted as upload');
            imgs.push(photo);
            if(check(field)!==1)throw Error('Pending upload missed');
            imgs.push({...avatar,nextElementSibling:null});
            if(check(field)!==2)throw Error('Draft profile photo not counted');
        """
        subprocess.run([shutil.which('node'),'-'],input=fixture,text=True,check=True,timeout=12)

    def test_different_customer_or_new_inbound(self):
        for html in (chat(name='Otro'),chat(bubble(role='user',text='Ya pagué'))):
            self.driver.page_source=html
            with self.assertRaises(transport.TransportError):
                self.send()
        self.permit.assert_not_called()
        self.editor.send_keys.assert_not_called()

    def test_older_messages_before_anchor_are_not_new_receipts(self):
        history=bubble('mid.older','user','Hola')
        def expanded(extra=''):
            return chat(extra).replace(bubble('mid.request','user','Busco Libro de prueba'),
                                       history+bubble('mid.request','user','Busco Libro de prueba'))
        self.driver.page_source=expanded()
        self.assertIsNone(transport._delivered(self.driver,self.reader,self.snap,QUOTE))
        self.editor.send_keys.side_effect=lambda key:setattr(self.driver,'page_source',expanded(bubble()))
        self.assertEqual(self.send()['messages'][-1]['id'],'mid.new')
        self.permit.assert_called_once_with()

    def test_recheck_after_lazy_loading_keeps_new_messages_for_context_validation(self):
        self.driver.page_source=chat(bubble('mid.new','user','Ya pagué'))
        with patch.object(self.reader.stop_event,'wait'):
            current=transport.stable_snapshot(self.driver,self.reader,self.snap)
        self.assertEqual(current['messages'][-1]['content'],'Ya pagué')
        self.permit.assert_not_called()

    def test_same_id_with_edited_message_is_not_safe(self):
        self.driver.page_source=chat().replace('Busco Libro de prueba','Ya no lo quiero')
        with self.assertRaises(transport.TransportError):
            self.send()
        self.permit.assert_not_called()

    def test_stop_or_restriction(self):
        self.reader.stop_event.set()
        with self.assertRaises(transport.TransportError):
            self.send()
        self.reader.stop_event.clear()
        self.guard.side_effect=transport.meta_turns.Restricted('restricción')
        with self.assertRaises(transport.meta_turns.Restricted):
            self.send()
        self.permit.assert_not_called()
        self.editor.send_keys.assert_not_called()

    def test_restriction_while_preparing_draft_propagates(self):
        self.guard.side_effect=[None,transport.meta_turns.Restricted('pausa')]
        with self.assertRaises(transport.meta_turns.Restricted):
            self.send()
        self.permit.assert_not_called()
        self.editor.send_keys.assert_not_called()

    def test_quote_already_present_is_not_repeated(self):
        self.driver.page_source=chat(bubble())
        self.snap=parse_conversation(self.driver.page_source,DEFAULT_URL)
        with self.assertRaises(transport.TransportError):
            self.send()
        self.permit.assert_not_called()
        self.editor.send_keys.assert_not_called()

    def test_permit_must_be_true(self):
        self.permit.return_value=1
        with self.assertRaises(transport.TransportError):
            self.send()
        self.editor.send_keys.assert_not_called()

    def test_incorrect_receipt_never_resends(self):
        self.editor.send_keys.side_effect=lambda key:setattr(self.driver,'page_source',chat(bubble(text='Libro $699')))
        with self.assertRaises(transport.TransportError):
            self.send()
        self.editor.send_keys.assert_called_once_with(Keys.ENTER)

    @patch.object(transport,'_image',return_value=b'photo')
    def test_photo_must_be_unique_and_outgoing(self,_):
        for tail in (bubble(role='user',text='<img>'),bubble(text='<img>')+bubble('mid.other',text='<img>'),
                     '<section data-message-id="mid.new"><img></section>'):
            self.driver.page_source=chat()
            self.preview=0
            self.editor.send_keys.side_effect=lambda key:setattr(self.driver,'page_source',chat(tail))
            with self.assertRaises(transport.TransportError):
                transport.send_photo(self.driver,self.reader,self.snap,PHOTO,self.permit)
        self.driver.page_source=chat()
        self.preview=0
        self.editor.send_keys.side_effect=lambda key:setattr(self.driver,'page_source',chat(bubble(text='<img>')))
        got=transport.send_photo(self.driver,self.reader,self.snap,PHOTO,self.permit)
        self.assertTrue(got['messages'][-1]['image_attachment'])
        self.assertEqual(self.permit.call_count,4)
        self.assertEqual(self.editor.send_keys.call_count,4)

    @patch.object(transport,'HTTPSConnectionPool')
    @patch.object(socket,'getaddrinfo')
    def test_private_network_redirect_size_and_contents(self,resolve,pool):
        resolve.return_value=[(None,None,None,None,('127.0.0.1',443))]
        for url in (PHOTO,PHOTO.replace('https','http'),PHOTO.replace('abebooks.com','abebooks.com.example'),
                    PHOTO.replace('pictures','user@pictures')):
            with self.assertRaises(transport.TransportError):
                transport._image(url)
        pool.assert_not_called()
        resolve.return_value=[(None,None,None,None,('8.8.8.8',443))]
        conn=pool.return_value.__enter__.return_value
        response=MagicMock(status=302,headers={'Content-Type':'image/jpeg'})
        conn.urlopen.return_value=response
        with self.assertRaises(transport.TransportError):
            transport._image(PHOTO)
        response.status=200
        response.headers['Content-Length']=str(transport.MAX_BYTES+1)
        with self.assertRaises(transport.TransportError):
            transport._image(PHOTO)
        del response.headers['Content-Length']
        image=io.BytesIO()
        Image.new('RGB',(200,320)).save(image,'JPEG')
        response.stream.return_value=[image.getvalue()]
        self.assertTrue(transport._image(PHOTO).startswith(b'\xff\xd8'))
        self.assertEqual(pool.call_args.args[0],'8.8.8.8')
        self.assertEqual(pool.call_args.kwargs['server_hostname'],'pictures.abebooks.com')
        self.assertFalse(conn.urlopen.call_args.kwargs['redirect'])

    def public(self,added):
        folder=self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(transport.jobs,'DB',Path(folder)/'test.sqlite3'))
        self.driver.current_url=PUBLIC
        self.article=comment(body='Busco Libro de prueba')
        self.enterContext(patch.object(transport.arepo_public,'snapshot',side_effect=lambda *_:dict(html=self.article)))
        self.enterContext(patch.object(transport,'_control',return_value=self.editor))
        self.editor.send_keys.side_effect=lambda key:setattr(self,'article',self.article+added)
        with transport.jobs.transaction() as db:
            db.execute("INSERT INTO ad_comments VALUES ('42','','Ana','Ana · hoy Busco Libro de prueba',0,0)")

    def test_public_has_own_reply_id_and_correct_parent(self):
        self.public(comment('43'))
        rows=transport.send_public(self.driver,self.reader,'42','Ana',QUOTE,self.permit)
        self.assertEqual(rows[-1][:2],('43','42'))
        self.assertEqual(rows[-1][4],1)
        self.editor.send_keys.assert_called_once_with(Keys.ENTER)

    def test_public_refuses_changed_context(self):
        self.public(comment('43'))
        self.article+=comment('44',sender='Ana',body='Ya no gracias')
        with self.assertRaises(transport.TransportError):
            transport.send_public(self.driver,self.reader,'42','Ana',QUOTE,self.permit)
        self.permit.assert_not_called()
        self.editor.send_keys.assert_not_called()

    def test_public_wrong_reply_author(self):
        self.public(comment('43',sender='Otra cuenta'))
        with self.assertRaises(transport.TransportError):
            transport.send_public(self.driver,self.reader,'42','Ana',QUOTE,self.permit)
        self.editor.send_keys.assert_called_once_with(Keys.ENTER)


if __name__=='__main__':
    unittest.main()
