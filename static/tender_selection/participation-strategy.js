/* Strategy is a transient preview. Reuse the existing economy executor and revision guard. */
(() => {
  const panel=document.querySelector('#ts-panel-analysis');
  if(!panel)return;
  const current=()=>panel.querySelector('[data-participation-strategy]');
  const preview=()=>current()?.querySelector('[data-strategy-preview]');
  const formatMoney=v=>v===null||v===undefined?'—':new Intl.NumberFormat('ru-RU',{minimumFractionDigits:2,maximumFractionDigits:2}).format(Number(v))+' ₽';
  const formatPct=v=>v===null||v===undefined?'—':new Intl.NumberFormat('ru-RU',{maximumFractionDigits:2}).format(Number(v))+'%';
  let dirty=false,refreshing=false,saving=false,valid=true,timer,controller,refreshController,version=0;
  const status=(form,text='')=>{const el=form?.querySelector('[data-strategy-status]');if(el){el.textContent=text;el.hidden=!text}};
  const number=form=>form.querySelector('[data-strategy-number]');
  const applyButton=form=>form?.querySelector('[data-strategy-apply]');
  const productDraft=()=>!!document.querySelector('#ts-panel-products [data-economy-actions]:not([hidden])');
  function clearPreview(){clearTimeout(timer);controller?.abort();controller=null}
  function toggleApply(form,canApply){const button=applyButton(form);if(button)button.disabled=!canApply||dirty||saving||productDraft()||Number(number(form).value)===Number(form.dataset.plan)}
  function setMarker(form){
    const lower=Number(form.dataset.lower),value=Number(number(form).value);
    const x=30+540*Math.max(0,Math.min(1,(value-lower)/(100-lower)));
    const marker=current()?.querySelector('[data-strategy-marker]');
    marker?.setAttribute('x1',x);marker?.setAttribute('x2',x);
  }
  function riskStatus(){
    const risk=panel.querySelector('[data-risk-level]')?.dataset.riskLevel;
    const el=current()?.querySelector('[data-strategy-risk]');
    if(!el||!risk)return;
    el.className='ts-risk-ink--'+risk;
    el.textContent=({low:'Низкий',medium:'Средний',high:'Высокий'})[risk]||'Нет полной оценки';
  }
  function markDirty(){
    dirty=true;valid=false;version++;clearPreview();
    if(refreshing)refreshController?.abort();
    const form=preview();toggleApply(form,false);
    if(form){for(const el of form.querySelectorAll('input[type=range],input[type=number],button'))el.disabled=true;}
    const note=current()?.querySelector('[data-strategy-stale]');if(note)note.hidden=false;
    if(!panel.hidden&&!saving)refresh();
  }
  async function refresh(){
    if(!dirty||refreshing||panel.hidden)return;
    refreshing=true;refreshController=new AbortController();const request=refreshController,revision=version;
    try{
      const url=new URL(location.href);url.searchParams.set('analysis_snapshot','1');url.searchParams.set('strategy_only','1');url.searchParams.delete('full_card');url.searchParams.delete('economy_preview');
      const response=await fetch(url,{cache:'no-store',signal:request.signal});
      if(!response.ok||response.redirected)throw Error('Не удалось обновить стратегию.');
      const doc=new DOMParser().parseFromString(await response.text(),'text/html');
      const fresh=doc.querySelector('[data-participation-strategy]');
      if(revision!==version)return;
      if(!fresh){dirty=false;return;}
      if(current())current().replaceWith(fresh);else panel.prepend(fresh);
      dirty=false;valid=true;riskStatus();
    }catch(error){if(error.name!=='AbortError'){const note=current()?.querySelector('[data-strategy-stale]');if(note){note.hidden=false;note.firstChild.textContent='Стратегия устарела. ';}}}
    finally{refreshing=false;if(revision!==version&&!saving&&!panel.hidden)refresh();}
  }
  async function run(form){
    controller?.abort();const request=new AbortController();controller=request;
    const d=number(form).value;
    try{
      const url=new URL(form.dataset.previewUrl,location.origin);url.searchParams.set('reduction_percent',d);url.searchParams.set('russia_delivery',form.dataset.delivery);url.searchParams.set('scenario_only','1');url.searchParams.set('revision',form.dataset.revision);
      let response=await fetch(url,{cache:'no-store',signal:request.signal});
      let payload=await response.json();
      if(!response.ok||payload.error)throw Error(payload.error||'Не удалось проверить сценарий.');
      if(controller!==request||form!==preview()||dirty)return;
      const e=payload.economy;
      if(!e||!e.complete||e.revision!==form.dataset.revision){markDirty();return;}
      for(const key of ['offer','profit','roi'])form.querySelector('[data-strategy-value="'+key+'"]').textContent=key==='roi'?formatPct(e[key]):formatMoney(e[key]);
      const permitted=Number(e.offer)>0&&Number(e.offer)<=Number(form.dataset.maxOffer);
      valid=permitted;toggleApply(form,permitted);
      status(form,permitted?'':'Цена вне допустимых границ.');
    }catch(error){if(error.name!=='AbortError'&&controller===request){valid=false;toggleApply(form,false);status(form,error.message);}}
  }
  function schedule(form,value){
    if(dirty||saving||!form)return;
    const input=number(form),slider=form.querySelector('[data-strategy-slider]');
    input.value=value;
    clearPreview();valid=false;toggleApply(form,false);
    if(!input.validity.valid||input.value===''){for(const el of form.querySelectorAll('[data-strategy-value]'))el.textContent='—';status(form,'Проверьте значение снижения.');return;}
    if(slider)slider.value=input.value;
    setMarker(form);status(form);
    timer=setTimeout(()=>run(form),50);
  }
  panel.addEventListener('input',event=>{
    const form=event.target.closest('[data-strategy-preview]');
    if(!form)return;
    if(event.target.matches('[data-strategy-number],[data-strategy-slider]'))schedule(form,event.target.value);
  });
  panel.addEventListener('click',async event=>{
    const button=event.target.closest('button');if(!button)return;
    if(button.matches('[data-strategy-reload]')){refresh();return;}
    const form=preview();if(!form||dirty||saving||!current()?.contains(button))return;
    if(button.matches('[data-strategy-pick]')){schedule(form,button.dataset.strategyPick);return;}
    if(button.matches('[data-strategy-reset]')){schedule(form,form.dataset.plan);return;}
    if(!button.matches('[data-strategy-apply]')||!valid)return;
    if(productDraft()){status(form,'Сохраните или отмените изменения экономики в Товарах.');return;}
    saving=true;toggleApply(form,false);status(form);
    for(const el of form.querySelectorAll('input[type=range],input[type=number],button'))el.disabled=true;
    try{
      const response=await fetch(form.dataset.saveUrl,{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':form.querySelector('[name=csrfmiddlewaretoken]').value},body:JSON.stringify({reduction_percent:number(form).value,russia_delivery:form.dataset.delivery,revision:form.dataset.revision,include_display:true})});
      const data=await response.json();if(!response.ok||data.error)throw Error(data.error||'Не удалось применить сценарий.');
      const saved=data.economy;
      if(!saved?.complete){markDirty();if(typeof window.tsRefreshProductSnapshot==='function')await window.tsRefreshProductSnapshot();return;}
      form.dataset.revision=data.revision;form.dataset.plan=data.reduction_percent;
      const label=form.querySelector('[data-strategy-plan-label]');if(label)label.textContent='План: '+formatPct(data.reduction_percent);
      const lower=Number(form.dataset.lower),x=30+540*(Number(data.reduction_percent)-lower)/(100-lower);
      const marker=form.querySelector('[data-strategy-plan-marker]');
      if(marker){marker.setAttribute('x1',x);marker.setAttribute('x2',x);marker.removeAttribute('visibility');const title=marker.querySelector('title');if(title)title.textContent='Сохранённый план '+formatPct(data.reduction_percent);}
      for(const key of ['offer','profit','roi'])form.querySelector('[data-strategy-value="'+key+'"]').textContent=key==='roi'?formatPct(saved[key]):formatMoney(saved[key]);
      const row=current()?.querySelector('[data-strategy-plan-row]');
      if(row&&row.cells.length===5){
        row.cells[1].textContent=formatPct(data.reduction_percent);row.cells[2].textContent=formatMoney(saved.offer);row.cells[3].textContent=formatMoney(saved.profit);row.cells[4].textContent=formatPct(saved.roi);
        const pick=row.querySelector('[data-strategy-pick]');if(pick)pick.dataset.strategyPick=data.reduction_percent;
        const good=Number(form.dataset.good),thin=Number(form.dataset.thin),roi=Number(saved.roi);
        row.cells[4].className='ts-strategy-roi--'+(roi>=good?'good':roi>=thin?'thin':Number(saved.profit)<0?'loss':'below');
      }
      data.roi_state=Number(saved.roi)>=Number(form.dataset.good)?'positive':Number(saved.roi)>=Number(form.dataset.thin)?'warning':'negative';
      document.dispatchEvent(new CustomEvent('ps-strategy-plan-saved',{detail:data}));
      if(data.full_refresh_required&&typeof window.tsRefreshProductSnapshot==='function')await window.tsRefreshProductSnapshot();
      status(form);
    }catch(error){status(form,error.message);}
    finally{saving=false;if(dirty)refresh();else{for(const el of form.querySelectorAll('input[type=range],input[type=number],button'))el.disabled=false;toggleApply(form,valid);}}
  });
  for(const event of ['ps-manual-price-saved','ps-product-economy-saved','ps-product-calculation-saved'])document.addEventListener(event,markDirty);
  document.addEventListener('ps-card-snapshot',()=>{if(!saving)markDirty()});
  new MutationObserver(()=>{if(!panel.hidden)refresh();}).observe(panel,{attributes:true,attributeFilter:['hidden']});
  const risk=panel.querySelector('#ts-risk-block');if(risk)new MutationObserver(riskStatus).observe(risk,{childList:true,subtree:true});
})();
