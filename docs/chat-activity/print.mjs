// Node 22+. Connect to a dedicated Chrome --remote-debugging-port=9267 profile.
import fs from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
const root = new URL('./', import.meta.url);
const targets = await (await fetch(process.env.CHAT_PDF_DEBUGGER || 'http://127.0.0.1:9267/json/list')).json();
const ws = new WebSocket(targets.find(target => target.type === 'page').webSocketDebuggerUrl);
await new Promise(resolve => ws.addEventListener('open', resolve, { once: true }));
let next = 0;
const pending = new Map();
ws.onmessage = event => {
  const message = JSON.parse(event.data);
  if (!pending.has(message.id)) return;
  const task = pending.get(message.id); pending.delete(message.id);
  message.error ? task.reject(message.error) : task.resolve(message.result);
};
const send = (method, params = {}) => new Promise((resolve, reject) => {
  const id = ++next; pending.set(id, { resolve, reject }); ws.send(JSON.stringify({ id, method, params }));
});
try {
  await send('Page.enable');
  await send('Emulation.clearDeviceMetricsOverride');
  await send('Page.navigate', { url: new URL('report.html', root).href });
  for (let i = 0; i < 50; i++) {
    const result = await send('Runtime.evaluate', { expression: 'document.querySelectorAll("section").length===5 && document.readyState==="complete"', returnByValue: true });
    if (result.result.value) break;
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  await send('Runtime.evaluate', { expression: 'window.diagramReady', awaitPromise: true });
  const diagrams = await send('Runtime.evaluate', { expression: 'Array.from(document.querySelectorAll("svg"), svg=>svg.outerHTML)', returnByValue: true });
  for (const [index, svg] of diagrams.result.value.entries()) {
    await fs.writeFile(new URL(`activity-${String(index + 1).padStart(2, '0')}.svg`, root), svg);
  }
  const pdf = await send('Page.printToPDF', { printBackground: true, preferCSSPageSize: true,
    displayHeaderFooter: false, paperWidth: 16.5354, paperHeight: 11.6929, marginTop: 0, marginBottom: 0, marginLeft: 0, marginRight: 0 });
  const filename = fileURLToPath(new URL('MindCare-Chat-AI-Activity-Diagram.pdf', root));
  await fs.writeFile(filename, Buffer.from(pdf.data, 'base64'));
  console.log(filename);
} finally { ws.close(); }
