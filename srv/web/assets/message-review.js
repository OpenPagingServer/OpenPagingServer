(() => {
  const estimated = document.querySelector('time[data-review-estimate]');
  if (estimated) {
    const date = new Date(estimated.dateTime);
    if (!Number.isNaN(date.getTime())) {
      estimated.textContent = date.toLocaleString(undefined, {dateStyle: 'medium', timeStyle: 'short'});
    }
  }

  let context;
  let playback;

  function setPlaying(button, playing) {
    button.dataset.state = playing ? 'playing' : 'stopped';
    button.setAttribute('aria-label', playing ? 'Stop audio' : 'Play audio');
    button.querySelector('.msg-audio-play').style.display = playing ? 'none' : '';
    button.querySelector('.msg-audio-stop').style.display = playing ? '' : 'none';
  }

  function playBuffer(buffer, signal) {
    return new Promise(resolve => {
      const source = context.createBufferSource();
      source.buffer = buffer;
      source.connect(context.destination);
      function finish() {
        signal.removeEventListener('abort', stop);
        source.onended = null;
        source.disconnect();
        resolve();
      }
      function stop() {
        source.stop();
        finish();
      }
      source.onended = finish;
      signal.addEventListener('abort', stop, {once: true});
      source.start();
    });
  }

  function playRecording(url, signal) {
    return new Promise((resolve, reject) => {
      const player = new Audio(url);
      function finish(error) {
        signal.removeEventListener('abort', stop);
        player.onended = null;
        player.onerror = null;
        if (error) reject(error);
        else resolve();
      }
      function stop() {
        player.pause();
        player.removeAttribute('src');
        player.load();
        finish();
      }
      player.onended = () => finish();
      player.onerror = () => finish(new Error('Recording unavailable'));
      signal.addEventListener('abort', stop, {once: true});
      player.play().catch(finish);
    });
  }

  async function waitForSilence(seconds, signal) {
    let remaining = seconds * 1000;
    while (remaining > 0 && !signal.aborted) {
      const interval = Math.min(remaining, 2147483647);
      await new Promise(resolve => {
        const timeout = setTimeout(finish, interval);
        function finish() {
          clearTimeout(timeout);
          signal.removeEventListener('abort', finish);
          resolve();
        }
        signal.addEventListener('abort', finish, {once: true});
      });
      remaining -= interval;
    }
  }

  document.addEventListener('click', async event => {
    const button = event.target.closest('[data-review-playlist]');
    if (!button) return;
    const status = document.getElementById('review-audio-status');
    if (playback) {
      const previous = playback;
      playback = null;
      previous.controller.abort();
      setPlaying(previous.button, false);
      if (previous.button === button) return;
    }
    const controller = new AbortController();
    const {signal} = controller;
    playback = {controller, button};
    if (status) status.hidden = true;
    setPlaying(button, true);
    try {
      const playlist = JSON.parse(button.dataset.reviewPlaylist);
      if (playlist.some(track => !track.stream)) {
        const AudioContext = window.AudioContext || window.webkitAudioContext;
        context ||= new AudioContext();
        await context.resume();
      }
      for (const track of playlist) {
        if (signal.aborted) break;
        if (track.stream) {
          await playRecording(track.url, signal);
        } else if (track.silence !== undefined) {
          await waitForSilence(track.silence, signal);
        } else {
          const response = await fetch(track.url, {signal});
          if (!response.ok) throw new Error('Audio unavailable');
          const buffer = await context.decodeAudioData(await response.arrayBuffer());
          if (!signal.aborted) await playBuffer(buffer, signal);
        }
      }
    } catch (_error) {
      if (!signal.aborted && status) status.hidden = false;
    } finally {
      if (playback?.controller === controller) {
        playback = null;
        setPlaying(button, false);
      }
    }
  });
})();
