// Full-resolution screen capture: collects the browser's own screencast frames (device pixels,
// 1080x1920 for a 360x640 page at 3x) with their timestamps and joins them into an MP4.
import fs from 'node:fs';
import path from 'node:path';
import { execFileSync } from 'node:child_process';

export async function startCapture(page, dir) {
  fs.rmSync(dir, { recursive: true, force: true });
  fs.mkdirSync(dir, { recursive: true });
  const frames = [];
  let front = page;   // only the tab in front is filmed, as on a phone
  const film = async target => {
    const client = await target.context().newCDPSession(target);
    client.on('Page.screencastFrame', async event => {
      if (target === front) {
        const file = path.join(dir, `f${String(frames.length).padStart(6, '0')}.jpg`);
        fs.writeFileSync(file, Buffer.from(event.data, 'base64'));
        frames.push({ file, at: event.metadata.timestamp });
      }
      try { await client.send('Page.screencastFrameAck', { sessionId: event.sessionId }); } catch (_) { /* tab closed */ }
    });
    await client.send('Page.startScreencast', { format: 'jpeg', quality: 95, everyNthFrame: 1 });
    return client;
  };
  const client = await film(page);
  return {
    /* A tab the app opens (the postage label) takes over the picture until it is closed. */
    async follow(other) {
      front = other;
      other.on('close', () => { front = page; });
      try { await film(other); } catch (_) { front = page; }
    },
    async stop(output, { tail = 0.6 } = {}) {
      await client.send('Page.stopScreencast');
      const lines = [];
      frames.sort((a, b) => a.at - b.at);
      frames.forEach((frame, index) => {
        const next = frames[index + 1];
        lines.push(`file '${frame.file}'`, `duration ${(next ? next.at - frame.at : tail).toFixed(4)}`);
      });
      if (frames.length) lines.push(`file '${frames.at(-1).file}'`);
      const list = path.join(dir, 'frames.txt');
      fs.writeFileSync(list, lines.join('\n') + '\n');
      execFileSync('ffmpeg', ['-v', 'error', '-y', '-f', 'concat', '-safe', '0', '-i', list,
        '-vf', 'fps=30,scale=1080:1920:flags=lanczos,format=yuv420p', '-c:v', 'libx264', '-crf', '16', '-preset', 'slow', output]);
      return { frames: frames.length, seconds: frames.length ? frames.at(-1).at - frames[0].at + tail : 0 };
    },
  };
}
