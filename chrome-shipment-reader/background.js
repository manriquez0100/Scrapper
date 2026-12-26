// Open a persistent extension page. No background keep-alive workarounds.
chrome.action.onClicked.addListener(async () => {
  const saved = await chrome.storage.session.get('readerTabId');
  if (saved.readerTabId !== undefined) {
    try { await chrome.tabs.update(saved.readerTabId, {active:true}); return; } catch {}
  }
  const tab = await chrome.tabs.create({url:chrome.runtime.getURL('reader.html')});
  await chrome.storage.session.set({readerTabId:tab.id});
});
