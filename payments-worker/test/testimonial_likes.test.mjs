import test from 'node:test';
import assert from 'node:assert/strict';
import {likeTestimonial,testimonialLikes} from '../src/testimonial_likes.js';

test('one visitor contributes once per comment and the carousel reads one summary document', async()=>{
  const votes=new Set();
  const counts={};
  const reads=[];
  const db={
    get:async path=>{reads.push(path);return path.endsWith('/summary')?{counts}:votes.has(path)?{ownerId:'visitor'}:null;},
    write:(path,data,precondition,merge)=>({path,data,precondition,merge}),
    call:async(path,{writes})=>{
      assert.equal(path,':commit');
      assert.equal(writes.length,2);
      const [vote,summary]=writes;
      assert.equal(vote.precondition.exists,false);
      assert.equal(summary.path,'testimonial_likes/summary');
      const field=summary.updateTransforms[0].fieldPath;
      assert.match(field,/^counts\.`comment-\d+`$/);
      if(votes.has(vote.path))throw {status:409};
      votes.add(vote.path);
      const key=field.slice(8,-1);
      counts[key]=(counts[key]||0)+1;
    }
  };
  await likeTestimonial(db,'visitor','comment-1','live');
  await likeTestimonial(db,'visitor','comment-1','live');
  await likeTestimonial(db,'other','comment-1','live');
  assert.deepEqual(await testimonialLikes(db,'live'),{'comment-1':2});
  assert.equal(reads.filter(path=>path.endsWith('/summary')).length,1);
  await assert.rejects(likeTestimonial(db,'visitor','comment-26','live'),{status:422});
});
