"use strict";

// Keep the same result rows and selection when changing the viewing layout.
const SceneBrowser = {
  expanded:false,
  initialize() {
    this.workspace=document.querySelector(".workspace");
    this.panel=document.querySelector(".scenes-panel");
    try {
      const height=Number(localStorage.getItem("starmap.scene-list-height"));
      if(height>=460&&height<=1400)this.height(height,false);
    } catch {}
    $("expandScenes").addEventListener("click",()=>this.expand(!this.expanded));
    $("sceneFilter").addEventListener("input",()=>this.filter());
    $("selectedScenesOnly").addEventListener("change",()=>this.filter());
    $("clearSceneFilter").addEventListener("click",()=>{this.reset();$("sceneFilter").focus();});
    const grip=$("sceneListResize");
    let drag=null;
    grip.addEventListener("pointerdown",event=>{
      if(event.button!==0||this.expanded)return;
      drag={y:event.clientY,height:this.panel.getBoundingClientRect().height};
      grip.setPointerCapture(event.pointerId);event.preventDefault();
    });
    grip.addEventListener("pointermove",event=>{if(drag)this.height(drag.height+drag.y-event.clientY,false);});
    const stop=()=>{if(drag){drag=null;this.height(this.panel.getBoundingClientRect().height);}};
    grip.addEventListener("pointerup",stop);grip.addEventListener("pointercancel",stop);
    grip.addEventListener("dblclick",()=>{this.workspace.style.removeProperty("--scenes-height");try{localStorage.removeItem("starmap.scene-list-height");}catch{}this.resizeMap();});
    grip.addEventListener("keydown",event=>{
      if(!["ArrowUp","ArrowDown","Home"].includes(event.key))return;
      event.preventDefault();this.height(event.key==="Home"?480:this.panel.getBoundingClientRect().height+(event.key==="ArrowUp"?50:-50));
    });
    document.addEventListener("keydown",event=>{
      if(event.key==="Escape"&&this.expanded&&!document.querySelector("dialog[open]")){
        this.expand(false);$("expandScenes").focus();
      }
    });
    new MutationObserver(()=>this.filter()).observe($("scenesBody"),{childList:true});
    this.filter();
  },
  resizeMap(){requestAnimationFrame(()=>{if(map)map.invalidateSize({pan:false});});},
  height(value,save=true){
    const height=Math.round(Math.max(460,Math.min(1400,value)));
    this.workspace.style.setProperty("--scenes-height",height+"px");
    $("sceneListResize").setAttribute("aria-valuenow",height);
    if(save)try{localStorage.setItem("starmap.scene-list-height",String(height));}catch{}
    this.resizeMap();
  },
  expand(value){
    this.expanded=value;this.workspace.classList.toggle("list-expanded",value);
    if(value){this.workspace.classList.remove("map-expanded");$("mapExpand").textContent="放大地图";$("mapExpand").setAttribute("aria-pressed","false");}
    $("expandScenes").textContent=value?"返回地图与列表":"展开列表";
    $("expandScenes").setAttribute("aria-pressed",String(value));
    this.workspace.scrollTop=0;this.resizeMap();
  },
  reset(){ $("sceneFilter").value="";$("selectedScenesOnly").checked=false;this.filter(); },
  filter(){
    const words=$("sceneFilter").value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const only=$("selectedScenesOnly").checked;
    const rows=[...$("scenesBody").querySelectorAll("tr")];
    let visible=0,selected=0;
    for(const row of rows){
      const checked=!!row.querySelector("input:checked");selected+=Number(checked);
      const text=(row.textContent+" "+row.dataset.key).toLowerCase();
      row.hidden=only&&!checked||!words.every(word=>text.includes(word));
      if(!row.hidden)visible++;
    }
    $("sceneVisibleCount").textContent=`显示 ${visible} / ${rows.length} · 已选 ${selected}`;
    $("sceneFilterEmpty").hidden=!rows.length||!!visible;
  }
};
