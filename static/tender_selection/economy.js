/* Server-side preview. Only explicit Save updates the estimate. */
(() => {
  const root = document.querySelector('#ts-panel-products');
  if (!root) return;
  let activeForm = null, baseline = null, dirty = false, busy = false, pending = false, valid = true, timer, controller;
  const formFor = () => root.querySelector('[data-economy-form]');
  const values = form => ({reduction_percent:form.elements.reduction_percent.value,russia_delivery:form.elements.russia_delivery.value,revision:form.elements.revision.value});
  const error = (form, message='') => { const el=form.querySelector('[data-economy-error]');if(el)el.textContent=message; };
  const readSnapshot = node => ({
    outputs:[...node.querySelectorAll('[data-economy-value]')].map(el=>[el.dataset.economyValue,el.textContent]),
    result:node.querySelector('[data-economy-results]')?.innerHTML,
    financials:new Map([...node.querySelectorAll('[data-product-finance]')].map(el=>[el.dataset.productFinance+':'+el.dataset.financeView,{html:el.innerHTML,state:el.dataset.financeState}])),
    note:node.querySelector('.ts-finance-explanation')?.innerHTML
  });
  function apply(form,snapshot) {
    if(!snapshot)return;
    for(const [key,value] of snapshot.outputs){const el=form.querySelector('[data-economy-value="'+key+'"]');if(el)el.textContent=value;}
    if(snapshot.result!==undefined)form.querySelector('[data-economy-results]').innerHTML=snapshot.result;
    root.querySelectorAll('[data-product-finance]').forEach(el=>{const data=snapshot.financials.get(el.dataset.productFinance+':'+el.dataset.financeView);if(data){el.innerHTML=data.html;el.dataset.financeState=data.state;}});
    const note=root.querySelector('.ts-finance-explanation');if(note&&snapshot.note!==undefined)note.innerHTML=snapshot.note;
  }
  function cancelPending(){clearTimeout(timer);controller?.abort();controller=null;pending=false;}
  function sync(form){
    const actions=form?.querySelector('[data-economy-actions]');if(!actions)return;
    actions.hidden=!dirty;actions.querySelector('[type=submit]').disabled=pending||busy||!valid;
    actions.querySelector('[data-economy-cancel]').disabled=busy;
    actions.querySelector('[data-economy-status]').textContent=busy?'Сохранение…':pending?'Пересчёт…':'';
  }
  async function preview(form){
    controller?.abort();const request=new AbortController();controller=request;pending=true;sync(form);
    try{
      const data=values(form),url=new URL(location.href);
      url.searchParams.set('analysis_snapshot','1');url.searchParams.set('economy_preview','1');url.searchParams.delete('full_card');
      url.searchParams.set('reduction',data.reduction_percent);url.searchParams.set('delivery',data.russia_delivery);
      const response=await fetch(url,{cache:'no-store',signal:request.signal});
      if(!response.ok||response.redirected){let message='Не удалось обновить расчёт.';try{message=(await response.json()).error||message;}catch{}throw Error(message);}
      const doc=new DOMParser().parseFromString(await response.text(),'text/html');
      if(!doc.querySelector('[data-economy-form]'))throw Error('Не удалось получить расчёт.');
      if(controller!==request||form!==formFor())return;
      apply(form,readSnapshot(doc));error(form);valid=true;
    }catch(e){if(e.name!=='AbortError'&&controller===request){valid=false;error(form,e.message);apply(form,baseline);}}
    finally{if(controller===request){pending=false;sync(form);}}
  }
  function schedule(form){cancelPending();pending=true;valid=false;sync(form);error(form);timer=setTimeout(()=>preview(form),180);}
  root.addEventListener('input',event=>{
    const form=event.target.closest('[data-economy-form]');if(!form||busy||!form.querySelector('[data-economy-actions]'))return;
    const slider=form.querySelector('[data-economy-slider]');
    if(event.target===slider)form.elements.reduction_percent.value=slider.value;
    else if(event.target===form.elements.reduction_percent){if(slider&&event.target.validity.valid)slider.value=event.target.value;}
    else if(event.target!==form.elements.russia_delivery)return;
    if(activeForm!==form||!dirty){activeForm=form;baseline=readSnapshot(root);}
    dirty=true;schedule(form);
  });
  root.addEventListener('click',event=>{
    const cancel=event.target.closest('[data-economy-cancel]');if(!cancel||busy)return;
    const form=cancel.closest('form');cancelPending();form.reset();apply(form,baseline);dirty=false;valid=true;sync(form);error(form);
  });
  root.addEventListener('submit',async event=>{
    const form=event.target.closest('[data-economy-form]');if(!form)return;event.preventDefault();
    if(!dirty||busy||pending||!valid)return;
    busy=true;sync(form);error(form);
    try{
      const response=await fetch(form.getAttribute('action'),{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':form.elements.csrfmiddlewaretoken.value},body:JSON.stringify(values(form))});
      const data=await response.json();if(!response.ok)throw Error(data.error||'Не удалось сохранить расчёт.');
      dirty=false;form.elements.revision.value=data.revision;
      await tsRefreshProductSnapshot();document.dispatchEvent(new CustomEvent('ps-product-calculation-saved'));
    }catch(e){error(formFor()||form,e.message||'Не удалось сохранить расчёт.');}
    finally{busy=false;sync(formFor()||form);}
  });
  // Product refreshes can replace the panel. Keep an uncommitted draft, but
  // preserve its old revision so a concurrent change can never be overwritten.
  function mount(){
    const form=formFor();if(!form||form===activeForm)return;
    const draft=dirty&&activeForm?values(activeForm):null;
    cancelPending();activeForm=form;baseline=readSnapshot(root);
    if(draft&&form.querySelector('[data-economy-actions]')){
      form.elements.reduction_percent.value=draft.reduction_percent;
      form.elements.russia_delivery.value=draft.russia_delivery;
      form.elements.revision.value=draft.revision;
      const slider=form.querySelector('[data-economy-slider]');if(slider)slider.value=draft.reduction_percent;
      schedule(form);
    }else{dirty=false;valid=true;sync(form);}
  }
  new MutationObserver(mount).observe(root,{childList:true,subtree:true});mount();
})();
