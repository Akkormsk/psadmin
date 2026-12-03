/* Pointer sorting of siblings only; the existing task executor owns all writes. */
(function () {
  "use strict";
  var active = null;
  function siblings(row) {
    return Array.from(row.parentElement.children).filter(function (node) {
      return node.dataset.wbSort === row.dataset.wbSort;
    });
  }
  function submit(handle, direction, anchor) {
    var form = document.getElementById(handle.dataset.wbGrip);
    if (!form) return;
    form.elements.direction.value = direction;
    form.elements.anchor_id.value = anchor || "";
    form.requestSubmit();
  }
  function clearTarget(state) {
    if (state.target) state.target.classList.remove("wb-drop-before", "wb-drop-after");
    state.target = null;
    state.direction = null;
  }
  function updateTarget(state) {
    clearTarget(state);
    var parent = state.row.parentElement.getBoundingClientRect();
    if (state.x < parent.left - 24 || state.x > parent.right + 24 ||
        state.y < parent.top - 24 || state.y > parent.bottom + 24) return;
    var rows = siblings(state.row);
    var nearest = null, distance = Infinity;
    rows.forEach(function (row) {
      var rect = row.getBoundingClientRect();
      var d = Math.max(rect.top - state.y, state.y - rect.bottom, 0);
      if (d < distance) { nearest = row; distance = d; }
    });
    if (!nearest || nearest === state.row) return;
    var rect = nearest.getBoundingClientRect();
    state.target = nearest;
    state.direction = state.y < (rect.top + rect.bottom) / 2 ? "before" : "after";
    nearest.classList.add("wb-drop-" + state.direction);
  }
  function frame() {
    if (!active || !active.dragging) return;
    var y = active.y, edge = 56;
    if (y < edge) window.scrollBy(0, -Math.ceil((edge-y)/5));
    else if (y > window.innerHeight-edge) window.scrollBy(0, Math.ceil((y-window.innerHeight+edge)/5));
    updateTarget(active);
    active.frame = requestAnimationFrame(frame);
  }
  function finish(event, cancelled) {
    var state = active;
    if (!state || (event && event.pointerId !== state.id)) return;
    var target = state.target, direction = state.direction;
    active = null;
    if (state.frame) cancelAnimationFrame(state.frame);
    clearTarget(state);
    state.row.classList.remove("wb-is-dragging");
    document.documentElement.classList.remove("wb-sorting");
    if (state.handle.hasPointerCapture(state.id)) state.handle.releasePointerCapture(state.id);
    if (!cancelled && state.dragging && target && direction) submit(state.handle, direction, target.dataset.wbSortId);
  }
  document.addEventListener("pointerdown", function (event) {
    var handle = event.target.closest("[data-wb-grip]");
    if (!handle || active || event.button !== 0 || !event.isPrimary) return;
    var row = handle.closest("[data-wb-sort]");
    if (!row || siblings(row).length < 2) return;
    active = {handle:handle, row:row, id:event.pointerId, x:event.clientX, y:event.clientY,
      startX:event.clientX, startY:event.clientY, dragging:false};
    handle.setPointerCapture(event.pointerId);
  });
  document.addEventListener("pointermove", function (event) {
    if (!active || event.pointerId !== active.id) return;
    active.x = event.clientX; active.y = event.clientY;
    if (!active.dragging && Math.hypot(active.x-active.startX,active.y-active.startY) >= 6) {
      active.dragging = true;
      active.row.classList.add("wb-is-dragging");
      document.documentElement.classList.add("wb-sorting");
      active.frame = requestAnimationFrame(frame);
    }
    if (active.dragging) { event.preventDefault(); updateTarget(active); }
  }, {passive:false});
  document.addEventListener("pointerup", function (event) { if(active && active.id===event.pointerId && active.dragging){active.x=event.clientX;active.y=event.clientY;updateTarget(active);} finish(event,false); });
  document.addEventListener("pointercancel", function (event) { finish(event,true); });
  document.addEventListener("lostpointercapture", function (event) { finish(event,true); });
  document.addEventListener("click", function (event) {
    if (event.target.closest("[data-wb-grip]")) { event.preventDefault(); event.stopPropagation(); }
  }, true);
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape" && active) { finish(null,true); return; }
    var handle = event.target.closest("[data-wb-grip]");
    if (!handle || active || !["ArrowUp","ArrowDown"].includes(event.key)) return;
    event.preventDefault();
    var row = handle.closest("[data-wb-sort]"), rows = siblings(row), index = rows.indexOf(row);
    if ((event.key==="ArrowUp" && index>0) || (event.key==="ArrowDown" && index<rows.length-1))
      submit(handle,event.key==="ArrowUp"?"up":"down");
  });
})();
