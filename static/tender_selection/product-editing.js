async function tsRefreshProductSnapshot({editorData=null,sourceId='',stepId=''}={}) {
  const panel=document.querySelector('#ts-panel-products'),current=panel?.querySelector('[data-analysis-result]');
  if(!panel||!current)throw new Error('Не удалось найти вкладку товаров. Обновите карточку.');
  const openStep=stepId?String(stepId):current.querySelector('[data-step-id][open]')?.dataset.stepId||'';
  const panelScroll=panel.scrollTop,windowScroll=window.scrollY;
  const url=new URL(location.href);url.searchParams.set('analysis_snapshot','1');url.searchParams.delete('full_card');
  const fresh=await fetch(url,{cache:'no-store'});
  if(!fresh.ok||fresh.redirected)throw new Error('Изменения сохранены. Обновите карточку для просмотра.');
  const snapshot=new DOMParser().parseFromString(await fresh.text(),'text/html'),block=snapshot.querySelector('[data-analysis-result]');
  if(!block)throw new Error('Изменения сохранены. Обновите карточку для просмотра.');
  current.replaceWith(block);
  if(editorData){const badge=document.querySelector('[data-card-refresh="tab-badge-products"] .ts-tab-badge');if(badge)badge.textContent=`${editorData.items.length} поз.`}
  document.dispatchEvent(new CustomEvent('ps-card-snapshot',{detail:{document:snapshot}}));
  await Promise.resolve();
  if(sourceId){const target=block.querySelector(`#product-source-${CSS.escape(String(sourceId))}`);target?.querySelector('[data-product-select]')?.click()}
  if(openStep){const details=block.querySelector(`[data-step-id="${CSS.escape(openStep)}"]`);if(details)details.open=true}
  panel.scrollTop=panelScroll;window.scrollTo({top:windowScroll});
  return {snapshot,block};
}

(() => {
  let editor, original, draft, editorMode = 'edit', addedKey = '', saving = false;
  const root = document.querySelector('#ts-panel-products');
  if (!root) return;
  editor = root.querySelector('[data-product-editor]');
  const escape = value => { const node=document.createElement('span');node.textContent=value??'';return node.innerHTML.replaceAll('"','&quot;'); };
  const csrf = () => document.querySelector('[name="csrfmiddlewaretoken"]')?.value || '';
  function status(message){editor.querySelector('[data-product-edit-status]').textContent=message}
  // Format decimal strings for display only; never round or rewrite the saved draft.
  const compactDecimal=value=>String(value??'').replace(/(\.\d*?[1-9])0+$/,'$1').replace(/\.0+$/,'');
  function input(row,name,label,{numeric=false,locked=false,readonly=false}={}){return `<label class="ts-product-inline-field${locked?' is-locked':''}"><span class="ts-product-field-label">${label}</span><input data-field="${name}" aria-label="${label}" placeholder="${label}" value="${escape(numeric?compactDecimal(row[name]):row[name])}" ${numeric?'inputmode="decimal"':''} ${locked?'data-locked-field readonly':''} ${readonly?'readonly':''}></label>`}
  const friendlyUnit=value=>String(value||'').replaceAll('[2*]','²').replaceAll('[3*]','³').replaceAll('^2','²').replaceAll('^3','³');
  const unitCollator=new Intl.Collator('ru',{numeric:true,sensitivity:'base'});
  function unitSelect(row){
    const current=String(row.unit||''),shown=friendlyUnit(current);
    const units=[...draft.units].sort((a,b)=>unitCollator.compare(a.name,b.name)||unitCollator.compare(a.code,b.code));
    const selected=units.find(unit=>unit.symbol===current)||units.find(unit=>friendlyUnit(unit.symbol)===shown);
    const options=[selected?'':`<option value="${escape(current)}" selected>${escape(shown)}</option>`,...units.map(unit=>`<option value="${escape(unit.symbol)}" ${unit===selected?'selected':''}>${escape(unit.name)} — ${escape(friendlyUnit(unit.symbol))} (${escape(unit.code)})</option>`)].join('');
    const title=selected?`${selected.name} (${selected.code})`:shown;
    return `<label class="ts-product-inline-field ts-product-unit-field"><span class="ts-product-field-label">Единица ОКЕИ</span><select data-field="unit" data-customized="true" class="ts-product-unit-select" aria-label="Единица измерения ОКЕИ" title="${escape(title)}">${options}</select><span class="ts-product-unit-short" aria-hidden="true">${escape(shown)}</span></label>`;
  }
  function financialCells(entry){const cells=entry?[...entry.querySelectorAll('.ts-finance-cell')].slice(1).map(node=>node.outerHTML):[];while(cells.length<3)cells.push(`<span class="ts-finance-cell" data-label="${['РРЦ','Себестоимость','Прибыль*'][cells.length]}"><b>—</b></span>`);return cells.join('')}
  function inlineRow(row,entry=null){
    const component=String(row.key).startsWith('component-'),fresh=String(row.key).startsWith('new-'),locked=Boolean(row.source_locked&&!component);
    const node=document.createElement('div');node.className='ts-product-inline-edit';node.dataset.editKey=row.key;node.dataset.productInlineEdit='';
    node.innerHTML=`<span class="ts-product-inline-name" title="${escape(row.source_label||(component?'Компонент рабочего состава':'Добавлен вручную'))}">${input(row,'name','Наименование')}</span>
      <span class="ts-product-inline-quantity">${input(row,'quantity',component?'В составе':'Количество',{numeric:true,locked})}</span>
      <span class="ts-product-inline-unit">${unitSelect(row)}</span>
      <span class="ts-product-inline-finance"><span class="ts-finance-values">${component?(entry?.querySelector('.ts-finance-cell')?.outerHTML||'<span class="ts-finance-cell"><b>—</b></span>'):input(row,'nmck','НМЦК, ₽',{numeric:true,locked})}${financialCells(entry)}</span></span>
      <button type="button" class="ts-product-remove" data-remove-product title="${locked?'Исключить исходный товар':'Удалить товар'}" aria-label="${locked?'Исключить исходный товар':'Удалить товар'}">×</button>`;
    return node;
  }
  function clearInline(){root.querySelectorAll('[data-product-inline-edit]').forEach(node=>node.remove());root.querySelectorAll('[data-product-edit-key]>[data-product-select]').forEach(node=>node.hidden=false)}
  function render(){clearInline();if(editorMode==='add'){root.querySelector('[data-products-list]')?.append(inlineRow(find(addedKey)));return}root.querySelectorAll('[data-product-edit-key]').forEach(entry=>{const row=find(entry.dataset.productEditKey),view=entry.querySelector(':scope>[data-product-select]');if(!row||!view)return;view.hidden=true;entry.insertBefore(inlineRow(row,view),view)})}
  function toggle(editing){editor.querySelector('[data-product-view-actions]').hidden=editing;editor.querySelector('[data-product-edit-actions]').hidden=!editing;editor.querySelector('[data-product-edit-table]').hidden=true;root.toggleAttribute('data-products-editing',editing);if(!editing)clearInline()}
  function readState(){return JSON.parse(root.querySelector('#ts-product-editor-data').textContent)}
  function newRow(){return {key:'new-'+crypto.randomUUID(),name:'',quantity:'1',unit:'шт',mode:'route',nmck:'',material:'',application:'',logistics:'',group:'',cost_entry:'total',total:'',components:[],source_locked:false,source_label:'Добавлен вручную'};}
  function start(mode='edit'){if(draft)return null;editor=root.querySelector('[data-product-editor]');original=readState();draft=structuredClone(original);draft.confirmations={quantity:[],nmck:[],exclusions:[]};editorMode=mode;addedKey='';let row=null;if(mode==='add'){row=newRow();draft.items.push(row);addedKey=row.key}render();toggle(true);status('');return row}
  function find(key){for(const row of draft.items){if(row.key===key)return row;const child=row.components?.find(item=>item.key===key);if(child)return child}}
  function dirty(){return draft&&JSON.stringify(draft)!==JSON.stringify(original)}
  function cancel(){draft=null;editorMode='edit';addedKey='';toggle(false);status('')}
  async function postState(state){const response=await fetch(editor.dataset.saveUrl,{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':csrf()},body:JSON.stringify(state)});let data;try{data=await response.json()}catch{throw new Error('Сервер вернул некорректный ответ. Данные не изменены.')}if(!response.ok)throw new Error(data.error||'Не удалось сохранить товары.');return data}
  async function refreshCard(data){await tsRefreshProductSnapshot({editorData:data});root.removeAttribute('data-products-editing');editor=root.querySelector('[data-product-editor]')}
  root.addEventListener('input',event=>{const input=event.target.closest('[data-field]');if(!draft||!input)return;find(input.closest('[data-edit-key]').dataset.editKey)[input.dataset.field]=input.value});
  root.addEventListener('change',event=>{const select=event.target.closest('.ts-product-unit-select');if(!draft||!select)return;const row=find(select.closest('[data-edit-key]').dataset.editKey);if(!row)return;row.unit=select.value;select.title=select.selectedOptions[0]?.textContent||select.value;select.parentElement.querySelector('.ts-product-unit-short').textContent=friendlyUnit(select.value)});
  root.addEventListener('click',async event=>{
    const button=event.target.closest('button');if(!button||saving)return;
    if(button.matches('[data-product-edit]')){start('edit');root.querySelector('[data-product-inline-edit] input:not(:disabled)')?.focus()}
    if(button.matches('[data-product-add]')){const row=start('add');if(row)root.querySelector(`[data-edit-key="${row.key}"] input:not(:disabled)`)?.focus()}
    if(button.matches('[data-product-cancel]'))cancel();
    if(button.matches('[data-remove-product]')){const node=button.closest('[data-edit-key]'),key=node.dataset.editKey,row=find(key);if(row.source_locked&&!confirm('Исключить исходный товар из рабочего перечня? Исходные данные и история сохранятся.'))return;if(row.source_locked)draft.confirmations.exclusions.push(key);draft.items=draft.items.filter(item=>item.key!==key);draft.items.forEach(item=>item.components=item.components.filter(child=>child.key!==key));if(editorMode==='add'&&key===addedKey)cancel();else node.remove()}
    if(button.matches('[data-product-rename]')){const form=root.querySelector(`[data-product-rename-form][data-commercial-id="${button.dataset.commercialId}"]`);form.hidden=false;form.querySelector('input').focus()}
    if(button.matches('[data-product-rename-cancel]'))button.closest('form').hidden=true;
    if(button.matches('[data-product-save]')){if(draft.confirmations.quantity.length||draft.confirmations.nmck.length||draft.confirmations.exclusions.length){if(!confirm('Сохранить отклонения от извещения? Исходные данные останутся неизменными, зависимые маршруты будут проверены.'))return}saving=true;status('Сохраняю…');const controls=[...root.querySelectorAll('[data-product-editor] button,[data-product-inline-edit] button,[data-product-inline-edit] input,[data-product-inline-edit] select')];controls.forEach(node=>{node.dataset.wasDisabled=node.disabled?'1':'0';node.disabled=true});try{const data=await postState(draft);original=data;draft=null;status('Сохранено · обновляю сводку…');await refreshCard(data);status('Сохранено')}catch(error){if(!draft)toggle(false);status(error.message)}finally{saving=false;controls.forEach(node=>{if(node.isConnected)node.disabled=node.dataset.wasDisabled==='1';delete node.dataset.wasDisabled})}}
  });
  root.addEventListener('click',event=>{const input=event.target.closest('[data-locked-field][readonly]');if(!draft||!input)return;const node=input.closest('[data-edit-key]'),row=find(node.dataset.editKey),fieldName=input.dataset.field;if(!confirm(`Разблокировать ${fieldName==='nmck'?'НМЦК':'количество'}? Рабочее значение будет отличаться от извещения, а маршрут и расчёт потребуют проверки.`))return;draft.confirmations[fieldName].push(row.key);input.readOnly=false;input.classList.add('is-unlocked');input.focus()});
  root.addEventListener('submit',async event=>{const form=event.target.closest('[data-product-rename-form]');if(!form)return;event.preventDefault();const state=readState(),row=state.items.find(item=>item.key===`good-${form.dataset.commercialId}`),message=form.querySelector('[data-product-rename-status]');if(!row){message.textContent='Товар изменился. Обновите карточку.';return}row.name=form.elements.name.value;form.querySelectorAll('button,input').forEach(node=>node.disabled=true);message.textContent='Сохраняю…';try{const data=await postState(state);await refreshCard(data)}catch(error){message.textContent=error.message;form.querySelectorAll('button,input').forEach(node=>node.disabled=false)}});
  window.addEventListener('beforeunload',event=>{if(!dirty()&&!saving)return;event.preventDefault();event.returnValue=''});
  window.psConfirmProductLeave=()=>{if(saving){alert('Дождитесь завершения сохранения.');return false}if(!dirty())return true;if(!confirm('Есть несохранённые изменения. Выйти и отменить их?'))return false;return true};
  document.addEventListener('click',event=>{if(!dirty()||!event.target.closest('a[href],[role="tab"],[data-workspace-close]'))return;if(!window.psConfirmProductLeave()){event.preventDefault();event.stopImmediatePropagation()}else cancel()},true);
})();

function tsManualPriceNumber(form){const raw=String(form.elements.amount.value).trim().replace(/\s/g,'').replace(',','.');if(!raw)return null;const value=Number(raw);return Number.isFinite(value)&&value>=0?value:null}
function tsUpdateManualPricePreview(form){
  const mode=form.elements.mode.value,quantity=Number(form.closest('[data-manual-step-control]').dataset.priceQuantity||0),value=tsManualPriceNumber(form);
  form.querySelector('[data-manual-price-label]').textContent=mode==='unit'?'Цена за единицу':'Цена за весь тираж';
  form.querySelector('[data-manual-preview-label]').textContent=mode==='unit'?'За весь тираж':'Цена за единицу';
  form.querySelector('[data-manual-preview]').textContent=value===null||!quantity?'—':new Intl.NumberFormat('ru-RU',{maximumFractionDigits:2}).format(mode==='unit'?value*quantity:value/quantity)+'\u00a0₽';
  form.querySelectorAll('[data-manual-price-mode]').forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.manualPriceMode===mode)));
}
// Serialize price/route mutations, not typing or opening another stage.
let tsRouteSaveBusy=false;
function tsBeginRouteSave(){
  if(tsRouteSaveBusy)return 'Предыдущая цена ещё сохраняется.';
  if(document.querySelector('[data-economy-actions]:not([hidden]),[data-products-editing]'))return 'Сначала сохраните или отмените изменения экономики или товаров.';
  tsRouteSaveBusy=true;
  document.querySelector('#ts-panel-products')?.setAttribute('data-route-saving','');
  return '';
}
function tsEndRouteSave(){
  tsRouteSaveBusy=false;
  document.querySelector('#ts-panel-products')?.removeAttribute('data-route-saving');
}
function tsApplyRouteSave(result){
  const script=document.querySelector('#ts-product-editor-data');
  if(script&&result.editor){
    const previous=JSON.parse(script.textContent);
    script.textContent=JSON.stringify({...previous,...result.editor});
  }
  // Discard a background fragment requested before this confirmed mutation.
  document.dispatchEvent(new CustomEvent('ps-route-save-committed'));
  if(result.economy)document.dispatchEvent(new CustomEvent('ps-manual-price-saved',{detail:result.economy}));
}
async function tsPostManualPrice(control,data){
  const form=control.querySelector('[data-manual-step-price]'),error=form.querySelector('[data-manual-price-error]');
  const response=await fetch(form.getAttribute('action'),{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':data.csrfmiddlewaretoken},body:JSON.stringify(data)});
  let result;try{result=await response.json()}catch{throw new Error('Сервер вернул некорректный ответ. Цена не изменена.')}
  if(!response.ok)throw new Error(result.error||'Не удалось сохранить цену.');
  error.textContent='';
  const actions=control.querySelector('[data-manual-step-actions]');
  const meta=actions.querySelector('[data-manual-step-meta]');
  const open=actions.querySelector('[data-open-manual-price]');
  const automatic=actions.querySelector('[data-return-automatic]');
  if(data.action==='automatic'){
    if(meta){meta.hidden=true;meta.textContent='';}
    if(open)open.querySelector('span').textContent='Указать цену вручную';
    if(automatic)automatic.hidden=true;
  }else{
    if(meta){meta.hidden=false;meta.textContent='Изменено вручную · сохранено сейчас';}
    if(open)open.querySelector('span').textContent='Изменить цену';
    if(automatic)automatic.hidden=false;
  }
  form.hidden=true;
  actions.hidden=false;
  const economy=result.economy;
  if(economy?.product){
    for(const step of economy.product.route_steps||[]){
      const price=document.querySelector(`[data-route-step-price="${CSS.escape(step.id)}"]`);
      if(!price)continue;
      const source=price.querySelector('[data-route-step-source]');
      const total=price.querySelector('[data-route-step-total]');
      const unit=price.querySelector('[data-route-step-unit]');
      if(source)source.textContent=step.manual?'Вручную':'';
      if(total)total.textContent=step.total===null?'—':new Intl.NumberFormat('ru-RU',{minimumFractionDigits:2,maximumFractionDigits:2}).format(Number(step.total))+' ₽';
      if(unit)unit.textContent=step.unit===null?'':new Intl.NumberFormat('ru-RU',{minimumFractionDigits:2,maximumFractionDigits:2}).format(Number(step.unit))+' ₽ / ед.';
    }
  }
  if(data.action==='automatic'){form.elements.amount.value='';form.elements.mode.value='unit';}
  tsApplyRouteSave(result);
}
document.addEventListener('click',async event=>{
  const control=event.target.closest('[data-manual-step-control]');if(!control)return;
  const form=control.querySelector('[data-manual-step-price]'),actions=control.querySelector('[data-manual-step-actions]');
  if(event.target.closest('[data-open-manual-price]')){actions.hidden=true;form.hidden=false;tsUpdateManualPricePreview(form);form.elements.amount.focus();return}
  if(event.target.closest('[data-cancel-manual-price]')){form.hidden=true;actions.hidden=false;form.querySelector('[data-manual-price-error]').textContent='';return}
  const mode=event.target.closest('[data-manual-price-mode]');if(mode){form.elements.mode.value=mode.dataset.manualPriceMode;tsUpdateManualPricePreview(form);return}
  const automatic=event.target.closest('[data-return-automatic]');if(!automatic)return;
  const blocked=tsBeginRouteSave();
  if(blocked){actions.hidden=true;form.hidden=false;form.querySelector('[data-manual-price-error]').textContent=blocked;return;}
  const data=Object.fromEntries(new FormData(form));data.action='automatic';automatic.disabled=true;
  try{await tsPostManualPrice(control,data)}catch(error){actions.hidden=true;form.hidden=false;form.querySelector('[data-manual-price-error]').textContent=error.message;}
  finally{automatic.disabled=false;tsEndRouteSave();}
});
document.addEventListener('input',event=>{const form=event.target.closest('[data-manual-step-price]');if(form)tsUpdateManualPricePreview(form)});
document.addEventListener('submit',async event=>{
  const form=event.target.closest('[data-manual-step-price]');if(!form)return;event.preventDefault();
  const control=form.closest('[data-manual-step-control]'),button=form.querySelector('[type="submit"]'),error=form.querySelector('[data-manual-price-error]');
  if(tsManualPriceNumber(form)===null){error.textContent='Введите сумму не меньше нуля.';form.elements.amount.focus();return}
  const blocked=tsBeginRouteSave();if(blocked){error.textContent=blocked;return;}
  const data=Object.fromEntries(new FormData(form));button.disabled=true;error.textContent='';
  try{await tsPostManualPrice(control,data)}catch(problem){error.textContent=problem.message;}
  finally{button.disabled=false;tsEndRouteSave();}
});


// Route structure editor: local draft, one save; no AI or supplier requests.
(() => {
  function renumber(form) {
    const rows=[...form.querySelectorAll('[data-route-draft-row]')];
    rows.forEach((line,index)=>{
      const number=index+1;
      line.querySelector('[data-route-number]').textContent=number;
      line.querySelector('select').setAttribute('aria-label','Этап '+number);
      line.querySelector('[data-route-remove]').setAttribute('aria-label','Удалить этап '+number);
    });
    form.querySelector('[data-route-add]').disabled=rows.length>=12;
  }
  function row(form, id, process, name) {
    const item=document.createElement('li');
    const line=document.createElement('div');line.className='training-route__step ts-route-edit-row';line.dataset.routeDraftRow='';
    const number=document.createElement('span');number.className='ts-route-edit-number';number.dataset.routeNumber='';number.setAttribute('aria-hidden','true');
    if(id)line.dataset.stepId=id;
    const select=document.createElement('select');select.dataset.customized='true';select.required=true;select.setAttribute('aria-label','Этап маршрута');
    const empty=new Option('Выберите этап','');select.add(empty);
    const options=form.closest('[data-analysis-result]').querySelector('[data-route-process-options]');
    if(options)select.append(options.content.cloneNode(true));
    if(process && ![...select.options].some(o=>o.value===process))select.add(new Option(name,process));
    select.value=process||'';
    const remove=document.createElement('button');remove.type='button';remove.className='ts-route-edit-remove';remove.dataset.routeRemove='';remove.title='Удалить этап';
    remove.innerHTML='<svg width="16" height="16" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 10v6M14 10v6"/></svg>';
    line.append(number,select,remove);item.append(line);form.querySelector('[data-route-draft]').append(item);renumber(form);
    return select;
  }
  function close(slot,form){form.hidden=true;slot.querySelector('[data-product-calculation-body]').hidden=false;slot.querySelector('[data-route-edit]').setAttribute('aria-pressed','false');form.querySelector('[data-route-draft]').replaceChildren();form.querySelector('[data-route-edit-error]').textContent='';}
  document.addEventListener('click',event=>{
    const button=event.target.closest('[data-route-edit],[data-route-add],[data-route-remove],[data-route-cancel]');
    if(!button)return;
    const slot=button.closest('[data-product-calculation]'),form=slot?.querySelector('[data-route-structure-editor]');if(!form||form.dataset.saving)return;
    if(button.hasAttribute('data-route-edit')){
      if(!form.hidden){close(slot,form);return;}
      form.querySelector('[data-route-draft]').replaceChildren();
      for(const original of form.querySelectorAll('[data-route-original]'))row(form,original.dataset.stepId,original.dataset.processId,original.dataset.processName);
      slot.querySelector('[data-product-calculation-body]').hidden=true;form.hidden=false;button.setAttribute('aria-pressed','true');
    }else if(button.hasAttribute('data-route-cancel'))close(slot,form);
    else if(button.hasAttribute('data-route-remove')){button.closest('li').remove();renumber(form);}
    else if(form.querySelectorAll('[data-route-draft-row]').length<12)row(form,'','','').focus();
  });
  document.addEventListener('submit',async event=>{
    const form=event.target.closest('[data-route-structure-editor]');if(!form)return;event.preventDefault();
    if(form.dataset.saving)return;
    const slot=form.closest('[data-product-calculation]'),error=form.querySelector('[data-route-edit-error]');
    const rows=[...form.querySelectorAll('[data-route-draft-row]')];
    if(!rows.length){error.textContent='Добавьте хотя бы один этап.';return;}
    const blocked=tsBeginRouteSave();if(blocked){error.textContent=blocked;return;}
    const payload={source_id:Number(slot.dataset.sourceId),plan_id:Number(slot.dataset.routePlanId),
      revision:[...form.querySelectorAll('[data-route-original]')].map(node=>Number(node.dataset.stepId)),
      steps:rows.map(node=>({id:node.dataset.stepId?Number(node.dataset.stepId):null,process_id:Number(node.querySelector('select').value)}))};
    form.dataset.saving='1';form.querySelectorAll('button,select').forEach(node=>node.disabled=true);error.textContent='';
    try{
      const response=await fetch(form.getAttribute('action'),{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':form.elements.csrfmiddlewaretoken.value},body:JSON.stringify(payload)});
      const result=await response.json();if(!response.ok)throw Error(result.error||'Не удалось сохранить маршрут.');
      const holder=document.createElement('div');holder.innerHTML=result.html;
      const fresh=holder.querySelector('[data-product-calculation]');if(!fresh)throw Error('Маршрут сохранён. Обновите карточку.');
      slot.replaceWith(fresh);
      tsApplyRouteSave(result);
    }catch(problem){if(error.isConnected)error.textContent=problem.message;else window.alert(problem.message);}
    finally{delete form.dataset.saving;form.querySelectorAll('button,select').forEach(node=>node.disabled=false);renumber(form);tsEndRouteSave();}
  });
})();
