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
    note:node.querySelector('[data-rrp-info]')?.title
  });
  const money = value => value===null||value===undefined||value==='None'?'—':new Intl.NumberFormat('ru-RU',{minimumFractionDigits:2,maximumFractionDigits:2}).format(Number(String(value).replace(',','.')))+' ₽';
  const has = (object,key) => Object.prototype.hasOwnProperty.call(object,key);
  const states = {current:'',partial:'Рассчитана часть',stale:'Прежний расчёт',unknown:'Актуальность не подтверждена',unavailable:'Нет расчёта'};
  function applyFinance(node, finance) {
    if(finance.state!==undefined)node.dataset.financeState=finance.state;
    if(node.dataset.financeView==='footer'){
      const total=node.querySelector('.ts-product-cost-total');
      if(!total)return;
      if(has(finance,'purchase_total'))total.querySelector('b').textContent=money(finance.purchase_total);
      let unit=total.querySelector('small');
      if(has(finance,'purchase_unit')){
        if(finance.purchase_unit===null){unit?.remove()}
        else{if(!unit){unit=document.createElement('small');total.append(unit)}unit.textContent=money(finance.purchase_unit)+' / ед.'}
      }
    }else{
      const fields={НМЦК:'nmck',РРЦ:'rrp','Себестоимость':'purchase','Себестоимость (часть)':'purchase','Прибыль*':'profit'};
      node.querySelectorAll('.ts-finance-cell').forEach(cell=>{
        const key=fields[cell.dataset.label];if(!key)return;
        const totalKey=key==='profit'?'profit':key+'_total',unitKey=key+'_unit';
        const exact=finance.cells?.find(row=>fields[row.label]===key);
        if(exact){
          cell.dataset.label=exact.label;
          const bold=cell.querySelector('b');if(bold)bold.textContent=money(exact.total);
          cell.classList.toggle('is-provisional',Boolean(exact.provisional));
          cell.classList.toggle('is-known',exact.total!=null&&!exact.provisional);
          cell.classList.toggle('is-negative',exact.total!=null&&Number(exact.total)<0&&!exact.provisional);
          let small=cell.querySelector('small');
          if(exact.provisional||exact.unit!=null){if(!small){small=document.createElement('small');cell.append(small)}small.textContent=exact.provisional?'По сохранённому расчёту':money(exact.unit)+' / ед.';}
          else small?.remove();
          return;
        }
        if(key==='purchase'&&has(finance,totalKey)){
          cell.dataset.label=finance.complete?'Себестоимость':'Себестоимость (часть)';
        }
        if(has(finance,totalKey)){
          const value=finance[totalKey],bold=cell.querySelector('b');
          if(bold)bold.textContent=money(value);
          cell.classList.remove('is-provisional');cell.classList.toggle('is-known',value!==null);
          cell.classList.toggle('is-negative',value!==null&&Number(value)<0);
        }
        if(has(finance,unitKey)){
          let small=cell.querySelector('small');
          if(finance[unitKey]===null){small?.remove()}
          else{if(!small){small=document.createElement('small');cell.append(small)}small.textContent=money(finance[unitKey])+' / ед.'}
        }
      });
    }
    const status=node.querySelector('.ts-finance-status');
    if(status&&finance.state!==undefined){status.textContent=['stale','partial','unknown'].includes(finance.state)?'ⓘ':'';status.title=states[finance.state]||''}
  }
  function applyFinances(lines) {
    const byKey=new Map((lines||[]).map(row=>[row.finance_key,row.finance]));
    root.querySelectorAll('[data-product-finance]').forEach(node=>{
      const finance=byKey.get(node.dataset.productFinance);if(finance)applyFinance(node,finance);
    });
  }
  function updateRrpInfo(reduction){const note=root.querySelector('[data-rrp-info]');if(note)note.title=root.querySelector('#ts-economy-reduction[type=hidden]')?'По цене торгов, если она известна':'Плановое снижение '+new Intl.NumberFormat('ru-RU',{maximumFractionDigits:2}).format(Number(reduction))+'%';}
  function applyEconomy(display) {
    if(!display)return;
    for(const [key,value] of Object.entries({offer:display.offer,purchase:display.purchase,vat:display.vat,expenses:display.expenses})){
      const node=root.querySelector('[data-economy-value="'+key+'"]');if(node)node.textContent=money(value);
    }
    const results=root.querySelector('[data-economy-results]');
    if(results&&display.results_html!==undefined)results.innerHTML=display.results_html;
  }
  function apply(form,snapshot) {
    if(!snapshot)return;
    for(const [key,value] of snapshot.outputs){const el=form.querySelector('[data-economy-value="'+key+'"]');if(el)el.textContent=value;}
    if(snapshot.result!==undefined)form.querySelector('[data-economy-results]').innerHTML=snapshot.result;
    root.querySelectorAll('[data-product-finance]').forEach(el=>{const data=snapshot.financials.get(el.dataset.productFinance+':'+el.dataset.financeView);if(data){el.innerHTML=data.html;el.dataset.financeState=data.state;}});
    const note=root.querySelector('[data-rrp-info]');if(note&&snapshot.note!==undefined)note.title=snapshot.note;
  }
  function cancelPending(){clearTimeout(timer);controller?.abort();controller=null;pending=false;}
  async function fullPreview(form,data,signal){
    const url=new URL(location.href);
    url.searchParams.set('analysis_snapshot','1');url.searchParams.set('economy_preview','1');url.searchParams.delete('full_card');
    url.searchParams.set('reduction',data.reduction_percent);url.searchParams.set('delivery',data.russia_delivery);
    const response=await fetch(url,{cache:'no-store',signal});
    if(!response.ok)throw Error('Не удалось обновить расчёт.');
    const snapshot=new DOMParser().parseFromString(await response.text(),'text/html');
    if(!snapshot.querySelector('[data-economy-form]'))throw Error('Сервер вернул неполную сводку.');
    apply(form,readSnapshot(snapshot));
  }
  function sync(form){
    const actions=form?.querySelector('[data-economy-actions]');if(!actions)return;
    actions.hidden=!dirty;actions.querySelector('[type=submit]').disabled=pending||busy||!valid;
    actions.querySelector('[data-economy-cancel]').disabled=busy;
    actions.querySelector('[data-economy-status]').textContent=busy?'Сохранение…':pending?'Пересчёт…':'';
  }
  async function preview(form){
    controller?.abort();const request=new AbortController();controller=request;pending=true;sync(form);
    try{
      const data=values(form);
      const previewUrl=form.dataset.economyPreviewUrl;
      const url=new URL(previewUrl,location.origin);
      url.searchParams.set('reduction_percent',data.reduction_percent);
      url.searchParams.set('russia_delivery',data.russia_delivery);
      const response=await fetch(url,{cache:'no-store',signal:request.signal});
      const payload=await response.json();
      if(!response.ok||payload.error)throw Error(payload.error||'Не удалось обновить расчёт.');
      if(controller!==request||form!==formFor())return;
      if(payload.full_refresh_required)await fullPreview(form,data,request.signal);
      else{applyFinances(payload.lines);if(payload.total)applyFinances([{finance_key:'total',finance:payload.total}]);applyEconomy(payload.economy);}
      updateRrpInfo(data.reduction_percent);
      error(form);valid=true;
    }catch(e){if(e.name!=='AbortError'&&controller===request){valid=false;error(form,e.message);apply(form,baseline);}}
    finally{if(controller===request){pending=false;sync(form);}}
  }
  document.addEventListener('ps-strategy-plan-saved',event=>{
    const data=event.detail,form=formFor();
    if(!form||!data.economy||data.full_refresh_required)return;
    cancelPending();dirty=false;valid=true;
    for(const key of ['reduction_percent','russia_delivery','revision']){
      form.elements[key].value=data[key];form.elements[key].defaultValue=data[key];
    }
    const slider=form.querySelector('[data-economy-slider]');if(slider){slider.value=data.reduction_percent;slider.defaultValue=data.reduction_percent;}
    applyFinances(data.lines);if(data.total)applyFinances([{finance_key:'total',finance:data.total}]);
    applyEconomy(data.economy);updateRrpInfo(data.reduction_percent);baseline=readSnapshot(root);sync(form);
  });
  document.addEventListener('ps-manual-price-saved',event=>{
    const economy=event.detail,form=formFor();
    if(!economy)return;
    cancelPending();
    applyFinances(economy.lines||[economy.product].filter(Boolean));
    if(economy.total)applyFinances([{finance_key:'total',finance:economy.total}]);
    applyEconomy(economy.display);
    if(form&&economy.revision){
      form.elements.revision.defaultValue=economy.revision;
      if(!dirty)form.elements.revision.value=economy.revision;
      form.querySelector('[data-economy-new-estimate]')?.remove();
    }
    baseline=readSnapshot(root);
    if(dirty){valid=false;error(form,'Цена этапа изменилась. Отмените черновик экономики и начните заново.');}
    sync(form);
  });
  function schedule(form){cancelPending();pending=true;valid=false;sync(form);error(form);timer=setTimeout(()=>preview(form),80);}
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
      document.dispatchEvent(new CustomEvent('ps-product-economy-saved',{detail:data.summary}));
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
