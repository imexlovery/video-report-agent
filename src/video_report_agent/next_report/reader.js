function bindBriefReader(doc) {
  const $=s=>doc.querySelector(s), $$=s=>[...doc.querySelectorAll(s)];
  for(const box of $$('.scroll')){
    function indicate(){
      box.classList.toggle('wide',box.scrollWidth>box.clientWidth+1);
      box.classList.toggle('more',box.scrollLeft+box.clientWidth<box.scrollWidth-1);
    }
    // The overflow hint changes the observed box's height. Update outside resize delivery.
    indicate();
    new ResizeObserver(()=>requestAnimationFrame(indicate)).observe(box);
    box.addEventListener('scroll',indicate,{passive:true});
  }
  const nav = $('nav'), menu = $('#menu'), chapters = $$('main h2');
  function showMenu(show){
    nav?.classList.toggle('shown',show);
    menu.setAttribute('aria-expanded',String(show));
  }
  if(nav){
    menu.hidden=false;
    menu.onclick=()=>showMenu(!nav.classList.contains('shown'));
    doc.addEventListener('click',e=>{if(e.target!==menu)showMenu(false)});
    doc.addEventListener('keydown',e=>{if(e.key==='Escape')showMenu(false)});
    const links = $$('nav a');
    function sync(){
      const page=doc.scrollingElement;
      const end=page && page.scrollTop>0 && page.scrollTop+page.clientHeight>=page.scrollHeight-1;
      const index=end ? chapters.length-1 : chapters.findLastIndex(h=>h.getBoundingClientRect().top<=135);
      links.forEach((link,i)=>{
        if(index===i)link.setAttribute('aria-current','location');
        else link.removeAttribute('aria-current');
      });
    }
    doc.defaultView.addEventListener('scroll',sync,{passive:true});
    doc.defaultView.addEventListener('resize',sync);sync();
  }
}
