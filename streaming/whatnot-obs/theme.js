// Which stream this is. Add ?stream=pokemon or ?stream=onepiece to a page's address in OBS
// to show "Pokémon Stream" or "One Piece Stream". Colours stay Drop Rate. No game logos or characters.
(function () {
  const q = new URLSearchParams(location.search);
  const STREAMS = {
    droprate: { label: '',                 line: 'Graded slabs & raw hits' },
    pokemon:  { label: 'Pokémon Stream',   line: 'Pokémon singles, slabs & sealed' },
    onepiece: { label: 'One Piece Stream', line: 'One Piece singles, slabs & sealed' },
  };
  const key = q.get('stream') || q.get('theme');
  const name = STREAMS[key] ? key : 'droprate';
  window.DR_THEME = Object.assign({ name, spark: ['#22dff2', '#ffc83d', '#ff8a2b', '#ffffff'] }, STREAMS[name]);
})();
