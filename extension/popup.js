const $ = (id) => document.getElementById(id);

document.addEventListener('DOMContentLoaded', async () => {
  const { serverUrl } = await chrome.storage.local.get({ serverUrl: 'http://localhost:8000' });
  $('server').value = serverUrl;
});

$('go').addEventListener('click', async () => {
  const btn = $('go'), status = $('status');
  const server = $('server').value.trim().replace(/\/$/, '');
  await chrome.storage.local.set({ serverUrl: server });

  btn.disabled = true;
  status.className = 'status';
  status.textContent = 'Reading cookies…';

  try {
    const resp = await chrome.runtime.sendMessage({ type: 'collectAndSend', server });
    if (!resp.ok) throw new Error(resp.error || 'unknown error');
    status.className = 'status ok';
    status.textContent = `Sent ${resp.count} cookies to ${server}\n` +
                         `Account: ${resp.account || '(not logged in)'}`;
  } catch (e) {
    status.className = 'status err';
    status.textContent = 'Error: ' + e.message;
  } finally {
    btn.disabled = false;
  }
});
