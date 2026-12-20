'use strict';

(() => {
  const $ = id => document.getElementById(id);
  const { request, toast, reader } = window.OpenOBD;
  const start = $('terminal-start'), stop = $('terminal-stop'), pane = $('terminal'), empty = $('terminal-empty');
  let term, fitter, generation = 0, offset = 0, running = false, polling = false;
  let input = '', sending = false;
  let resizeTimer, readerTimer;

  // Formatted reader: pull Claude's answer text out of the terminal screen buffer (plain text only,
  // escape codes are already interpreted by xterm) and hand it to the Markdown reader.
  // Claude Code prefixes each assistant message with "⏺"; tool calls use the same marker but name a tool.
  const TOOL_LINE = /^⏺\s+(\S+\s+-\s+\S+.*\(MCP\)|[A-Za-z_]\w*\()/;
  function bufferLines() {
    const buffer = term.buffer.active, lines = [];
    for (let i = 0; i < buffer.length; i++) {
      const line = buffer.getLine(i);
      if (!line) continue;
      const text = line.translateToString(true);
      if (line.isWrapped && lines.length) lines[lines.length-1] += text;
      else lines.push(text);
    }
    return lines;
  }
  function extractAnswers() {
    const lines = bufferLines(), answers = [];
    for (let i = 0; i < lines.length; i++) {
      if (!lines[i].startsWith('⏺') || TOOL_LINE.test(lines[i])) continue;
      const block = [lines[i].replace(/^⏺\s?/, '')];
      let j = i + 1;
      for (; j < lines.length; j++) {
        const line = lines[j];
        if (/^[⏺>╭╰│✻✽·*]/.test(line) || /^\s*[─━]{6,}/.test(line)) break;
        if (line && !line.startsWith('  ')) break;
        block.push(line.replace(/^ {2}/, ''));
      }
      answers.push({ index: i, text: block.join('\n').replace(/\n{3,}/g, '\n\n').trim() });
      i = j - 1;
    }
    return answers;
  }
  function scheduleReader() {
    clearTimeout(readerTimer);
    readerTimer = setTimeout(() => {
      if (!term) return;
      for (const answer of extractAnswers().slice(-3)) {
        if (answer.text.length > 2) reader.add('Claude CLI', answer.text, `cli-${generation}-${answer.index}`);
      }
    }, 700);
  }

  function status(text) { $('terminal-status').textContent = text; }

  function show() {
    if (!window.Terminal || !window.FitAddon) throw new Error('Local terminal assets are missing. Run npm ci and npm run build.');
    if (term) return;
    pane.hidden = false;
    empty.hidden = true;
    const scale = Number(getComputedStyle(document.documentElement).getPropertyValue('--scale')) || 1;
    term = new window.Terminal({ cursorBlink: true, scrollback: 4000, convertEol: false,
      fontSize: Math.round(13 * scale), fontFamily: '"Adwaita Mono", "DejaVu Sans Mono", ui-monospace, monospace',
      theme: { background: '#0f1416', foreground: '#eef2f1', cursor: '#7fd6bf',
        black: '#12171a', blue: '#87abff', brightBlue: '#a7beff' } });
    fitter = new window.FitAddon.FitAddon();
    term.loadAddon(fitter);
    term.open(pane);
    fitter.fit();
    term.onData(data => {
      if (!running || input.length + data.length > 24000) return;
      input += data;
      void send();
    });
    new ResizeObserver(() => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        if (!pane.clientWidth || !pane.clientHeight) return;
        fitter.fit();
        if (running) request('/api/terminal/size', { generation, ...dimensions() }).catch(() => {});
      }, 100);
    }).observe(pane);
  }

  function dimensions() {
    return { cols: Math.min(280, Math.max(20, term.cols)), rows: Math.min(150, Math.max(5, term.rows)) };
  }

  async function send() {
    if (sending) return;
    sending = true;
    try {
      while (input && running) {
        const data = Array.from(input).slice(0, 7000).join('');
        input = input.slice(data.length);
        await request('/api/terminal/input', { generation, data });
      }
    } catch (error) { toast(error.message, true); }
    finally { sending = false; }
  }

  async function poll() {
    if (polling) return;
    polling = true;
    let more = false;
    try {
      do {
        const report = await request(`/api/terminal/out?generation=${generation}&offset=${offset}`);
        if (report.generation < generation) continue;
        more = report.more;
        generation = report.generation;
        offset = report.offset;
        running = report.running;
        start.hidden = running;
        stop.hidden = !running;
        if (running || report.data) show();
        if (report.reset && term) term.reset();
        if (report.data) {
          const bytes = Uint8Array.from(atob(report.data), character => character.charCodeAt(0));
          await new Promise(resolve => term.write(bytes, resolve));
          scheduleReader();
        }
        if (!report.available) {
          start.disabled = true;
          status('Claude Code CLI not installed on this workstation');
        } else if (running) {
          status('CLI running · evidence tools are read-only; connection_fix is allowlisted');
        } else if (report.exit !== null) {
          status(`CLI exited (${report.exit}) · capture runs independently`);
        }
      } while (running || more);
    } catch (error) {
      status(`Terminal connection lost · ${error.message}`);
      start.hidden = false;
      stop.hidden = true;
    } finally { polling = false; }
  }


  async function launchCli() {
    window.OpenOBD.assistantView?.('terminal');
    show();
    term.reset();
    const result = await request('/api/terminal/start', dimensions());
    generation = result.generation;
    offset = 0;
    input = '';
    running = true;
    status('Starting isolated Claude Code CLI…');
    term.focus();
    void poll();
    return result.generation;
  }

  async function ensureStarted() {
    if ($('assistant') && $('assistant').hidden) $('toggle-assistant')?.click();
    window.OpenOBD.assistantView?.('terminal');
    if (running && term) {
      term.focus();
      return generation;
    }
    start.disabled = true;
    try {
      return await launchCli();
    } finally { start.disabled = false; }
  }

  async function typeText(text) {
    if (!text) return;
    const already = running;
    const started = Date.now();
    while (!running && Date.now() - started < 8000) {
      await new Promise(resolve => setTimeout(resolve, 150));
    }
    if (!running) throw new Error('The Claude CLI is not running.');
    // Give a freshly launched TUI a moment to accept input.
    if (!already) await new Promise(resolve => setTimeout(resolve, 1600));
    if (!text.endsWith('\r') && !text.endsWith('\n')) text += '\r';
    input += text;
    await send();
    term?.focus();
  }

  start.addEventListener('click', async () => {
    start.disabled = true;
    try {
      await launchCli();
    } catch (error) { toast(error.message, true); status('CLI unavailable · capture runs independently'); }
    finally { start.disabled = false; }
  });
  stop.addEventListener('click', async () => {
    try { await request('/api/terminal/stop', {}); }
    catch (error) { toast(error.message, true); }
  });
  window.OpenOBD.terminal = { ensureStarted, typeText, isRunning: () => running };
  void poll();
})();
