// Enhancements only: theme toggle, mobile menu and print details. Never writes page content.
const $=id=>document.getElementById(id);const root=document.documentElement;
$('theme').setAttribute('aria-pressed',root.classList.contains('dark'));
$('theme').onclick=()=>{const dark=root.classList.toggle('dark');$('theme').setAttribute('aria-pressed',dark);try{localStorage.setItem('theme',dark?'dark':'light')}catch(e){}};
let closed=[];
addEventListener('beforeprint',()=>{closed=[...document.querySelectorAll('details:not([open])')];closed.forEach(d=>d.open=true)});
addEventListener('afterprint',()=>{closed.forEach(d=>d.open=false);closed=[]});
$('menu').onclick=()=> $('menu').setAttribute('aria-expanded',$('nav').classList.toggle('show'));
$('nav').onclick=()=>{$('nav').classList.remove('show');$('menu').setAttribute('aria-expanded',false)};
root.classList.add('enhanced');
