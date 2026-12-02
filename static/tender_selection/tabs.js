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
    document.addEventListener('ps-strategy-plan-saved', function (event) {
      var data=event.detail, e=data.economy;
      if(!e||!e.complete||data.actual_result)return;
      var fmt=new Intl.NumberFormat('ru-RU',{maximumFractionDigits:1});
      var container=workspace.querySelector('[data-card-refresh="tab-badge-results"]');
      if(container){var badge=container.querySelector('.ts-tab-badge');if(badge){badge.textContent='ROI '+fmt.format(Number(e.roi))+'%';badge.className='ts-tab-badge ts-tab-badge--'+(data.roi_state||'neutral');}}
      var panel=workspace.querySelector('#ts-panel-results [data-plan-result-summary]');
      if(panel){
        var profit=panel.querySelector('.ts-summary-value'),roi=panel.querySelector('.ts-summary-pill--roi');
        if(profit)profit.textContent='Прибыль '+new Intl.NumberFormat('ru-RU',{maximumFractionDigits:0}).format(Number(e.profit))+' ₽';
        if(roi)roi.textContent='ROI '+fmt.format(Number(e.roi))+'%';
      }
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
