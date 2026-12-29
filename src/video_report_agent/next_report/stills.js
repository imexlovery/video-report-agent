function bindStillGallery(doc) {
  const gallery = [...doc.querySelectorAll('.paper .still-image')];
  const panel = doc.querySelector('.still-viewer');
  if (!panel || typeof panel.showModal !== 'function') return;
  const photo = panel.querySelector('img');
  const [previous, next, close] = panel.querySelectorAll('button');
  let index = 0;
  function show(i) {
    index = (i + gallery.length) % gallery.length;
    const current = gallery[index];
    photo.src = current.src;
    photo.alt = current.alt;
    photo.classList.remove('zoom');
    photo.setAttribute('aria-pressed','false');
    const caption = current.closest('.moment').querySelector('.still-caption');
    const text = panel.querySelector('p');
    text.replaceChildren(...Array.from(caption.children, node => node.cloneNode(true)));
    text.firstElementChild.after(' ');
    panel.querySelector('.still-index').textContent = (index + 1) + ' / ' + gallery.length;
    if (!panel.open) panel.showModal();
    photo.parentElement.scrollTo(0,0);
  }
  gallery.forEach((image, i) => {
    image.tabIndex = 0;
    image.setAttribute('role','button');
    image.setAttribute('aria-label','放大原片画面 ' + image.alt);
    image.setAttribute('aria-haspopup','dialog');
    image.onclick = () => show(i);
    image.onkeydown = e => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); show(i); }
    };
  });
  previous.hidden = next.hidden = gallery.length === 1;
  previous.onclick = () => show(index - 1);
  next.onclick = () => show(index + 1);
  close.onclick = () => panel.close();
  photo.tabIndex = 0;
  photo.setAttribute('role','button');
  photo.setAttribute('aria-label','放大当前画面');
  photo.onclick = () => photo.setAttribute('aria-pressed', String(photo.classList.toggle('zoom')));
  photo.onkeydown = e => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); photo.click(); }
  };
  panel.onkeydown = e => {
    if (e.key === 'ArrowRight') show(index + 1);
    if (e.key === 'ArrowLeft') show(index - 1);
  };
  panel.onclick = e => {
    const r = panel.getBoundingClientRect();
    if (e.target === panel && (e.clientX < r.left || e.clientX > r.right ||
        e.clientY < r.top || e.clientY > r.bottom)) panel.close();
  };
}
