(()=>{
 if(window.top!==window || document.getElementById('relay-ops-button'))return;
 const btn=document.createElement('button');
 btn.id='relay-ops-button';
 btn.textContent='▥  运行看板';
 btn.style.cssText='position:fixed;right:18px;bottom:68px;z-index:1050;background:#136d62;color:white;border:1px solid #ffffff44;border-radius:22px;padding:10px 16px;font:600 14px system-ui;box-shadow:0 4px 16px #102c352b;cursor:pointer';
 let frame=null,timer,seq=0,previous;
 document.body.append(btn);
 const close=()=>{seq++;clearInterval(timer);if(frame){frame.remove();frame=null;document.body.style.overflow=previous;btn.focus()}};
 const open=()=>{
  if(frame)return;
  previous=document.body.style.overflow;
  document.body.style.overflow='hidden';
  frame=document.createElement('iframe');
  frame.title='运行看板';
  frame.src='/api/relay-ops/index.html';
  frame.style.cssText='position:fixed;inset:0;width:100%;height:100%;border:0;z-index:2147483646;background:white';
  document.body.append(frame);
  timer=setInterval(async()=>{try{const r=await fetch('/api/relay-ops/1.json',{cache:'no-store'});if(!r.ok)close()}catch{close()}},60000)
 };
 btn.onclick=open;
 window.addEventListener('pagehide',close);
 window.addEventListener('message',async e=>{
  if(!frame||e.origin!==location.origin||e.source!==frame.contentWindow)return;
  const {type,days}=e.data||{};
  if(type==='relay-close'){close();return}
  if(type!=='relay-refresh'||![1,7,14].includes(days))return;
  const id=++seq;
  try{
   const res=await fetch('/api/relay-ops/'+days+'.json',{cache:'no-store'});
   if(!res.ok)throw Error();
   const payload=await res.json();
   if(id===seq)e.source.postMessage({type:'relay-data',payload},location.origin);
  }catch{if(id===seq)e.source.postMessage({type:'relay-error',message:'读取失败，请重新登录管理后台。'},location.origin)}
 });
 if(location.hash==='#relay-ops')open();
})();
