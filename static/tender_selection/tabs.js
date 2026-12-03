(function () {
  document.querySelectorAll('[data-tender-tabs]').forEach(function (workspace) {
    var tabs = Array.from(workspace.querySelectorAll('[role="tab"]'));
    function activate(tab, focus) {
      tabs.forEach(function (candidate) {
        var selected = candidate === tab;
        candidate.setAttribute('aria-selected', String(selected));
        candidate.tabIndex = selected ? 0 : -1;
        document.getElementById(candidate.getAttribute('aria-controls')).hidden = !selected;
      });
      if (focus) tab.focus();
    }
    tabs.forEach(function (tab, index) {
      tab.addEventListener('click', function () { activate(tab, false); });
      tab.addEventListener('keydown', function (event) {
        var target;
        switch (event.key) {
          case 'ArrowRight': target = tabs[(index + 1) % tabs.length]; break;
          case 'ArrowLeft': target = tabs[(index + tabs.length - 1) % tabs.length]; break;
          case 'Home': target = tabs[0]; break;
          case 'End': target = tabs[tabs.length - 1]; break;
          default: return;
        }
        event.preventDefault();
        activate(target, true);
      });
    });
    // The contextual blocker link must work even on repeat clicks with the same URL hash.
    workspace.addEventListener('click', function (event) {
      var link = event.target.closest('[data-strategy-products-link]');
      if (!link || event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      var tab = tabs.find(function (candidate) { return candidate.getAttribute('aria-controls') === 'ts-panel-products'; });
      if (!tab) return;
      event.preventDefault();
      activate(tab, true);
      document.getElementById('ts-panel-products').scrollIntoView({block:'start'});
    });
    function revealAnchor() {
      var target = document.getElementById(window.location.hash.slice(1));
      var panel = target && target.closest('.ts-tab-panel');
      if (!panel || !workspace.contains(panel)) return;
      var tab = tabs.find(function (candidate) {
        return candidate.getAttribute('aria-controls') === panel.id;
      });
      if (tab) activate(tab, false);
    }
    var badgeRequest;
    function resultNotice(label) {
      var container = workspace.querySelector('[data-card-refresh="tab-badge-results"]');
      if (!container) return;
      var badge = document.createElement('small');
      badge.className = 'ts-tab-badge';
      badge.textContent = label;
      container.replaceChildren(badge);
    }
    function updateResultEconomy(e) {
      var table = workspace.querySelector('[data-results-live]');
      if (!table || !e) return;
      var known = e.actual_price !== null && e.actual_price !== undefined && e.actual_price !== '';
      var complete = known && e.complete;
      function val(x) { return x === null || x === undefined || x === '' || x === 'None' ? null : Number(x); }
      var money = new Intl.NumberFormat('ru-RU', {minimumFractionDigits:2, maximumFractionDigits:2});
      var pct = new Intl.NumberFormat('ru-RU', {maximumFractionDigits:2});
      table.querySelectorAll('[data-result-current]').forEach(function (cell) {
        var key=cell.dataset.resultCurrent, value=val(e[key]);
        if ((key==='offer' && !known) || (!complete && ['purchase','vat','expenses','profit','roi'].includes(key))) value=null;
        cell.textContent = value === null || !Number.isFinite(value) ? '—' : (key==='roi' ? pct.format(value)+'%' : money.format(value)+' ₽');
      });
      var oldProfit=val(table.dataset.planProfit), profit=complete?val(e.profit):null;
      var delta=oldProfit===null || profit===null ? null : profit-oldProfit;
      var row=workspace.querySelector('[data-result-delta-row]'), target=workspace.querySelector('[data-result-delta]');
      if(row&&target){row.hidden=delta===null;target.textContent=delta===null?'—':money.format(delta)+' ₽';target.className=delta===null?'':delta<0?'ts-risk-ink--high':delta>0?'ts-risk-ink--low':'';}
      var close=workspace.querySelector('[data-result-complete]'), note=workspace.querySelector('[data-result-incomplete]');
      if(close)close.hidden=!complete;if(note)note.hidden=!!complete;
    }
    document.addEventListener('ps-manual-price-saved', function(event) {
      if (!event.detail?.full_refresh_required) updateResultEconomy(event.detail?.display);
    });
    document.addEventListener('ps-card-snapshot', function(event) {
      var data=event.detail?.document?.querySelector('#ts-result-finance-data');
      if(data){try{updateResultEconomy(JSON.parse(data.textContent));}catch(error){}}
    });
    document.addEventListener('ps-strategy-plan-saved', function (event) {
      var data=event.detail, e=data.economy;
      if(!e||!e.complete||data.actual_result)return;
      var fmt=new Intl.NumberFormat('ru-RU',{maximumFractionDigits:1});
      var container=workspace.querySelector('[data-card-refresh="tab-badge-results"]');
      if(container){var badge=container.querySelector('.ts-tab-badge');if(badge){badge.textContent='ROI '+fmt.format(Number(e.roi))+'%';badge.className='ts-tab-badge ts-tab-badge--'+(data.roi_state||'neutral');}}

    });
    document.addEventListener('ps-product-economy-saved', function () {
      resultNotice('Расчёт обновлён');
    });
    document.addEventListener('ps-product-calculation-saved', async function () {
      if (badgeRequest) badgeRequest.abort();
      var request = new AbortController();
      badgeRequest = request;
      resultNotice('Расчёт обновлён');
      document.dispatchEvent(new CustomEvent('ps-product-finance-refreshing'));
      try {
        var url = new URL(window.location.href);
        url.searchParams.set('analysis_snapshot', '1');
        url.searchParams.set('full_card', '1');
        var response = await fetch(url, {cache: 'no-store', signal: request.signal});
        if (!response.ok || response.redirected) throw new Error('Navigation unavailable');
        var parsed = new DOMParser().parseFromString(await response.text(), 'text/html');
        if (badgeRequest !== request) return;
        workspace.querySelectorAll('[data-card-refresh^="tab-badge-"]').forEach(function (container) {
          var fresh = parsed.querySelector('[data-card-refresh="' + container.dataset.cardRefresh + '"]');
          if (fresh) container.innerHTML = fresh.innerHTML;
        });
        document.dispatchEvent(new CustomEvent('ps-card-snapshot', {detail:{document:parsed}}));
      } catch (error) {
        if (error.name !== 'AbortError' && badgeRequest === request) {
          resultNotice('Сводка не обновлена');
          document.dispatchEvent(new CustomEvent('ps-product-finance-error'));
        }
      }
    });
    window.addEventListener('hashchange', revealAnchor);
    revealAnchor();
  });
})();
