// 看板表格交互：行内编辑、审核与结算模态、拖拽调序、筛选与批量操作（#175 出仓）。
// 模板相关的值与端点由页面注入的 window.BOARD_BOOTSTRAP 提供。
(function () {
  "use strict";
  var BOARD = window.BOARD_BOOTSTRAP;
(function () {
  "use strict";
  // 令牌取服务端渲染值：父域与主机域同名 cookie 并存时，document.cookie 读到第一个，
  // Django 校验最后一个，两者不一致会让行内提交全部 403
  var CSRF = document.querySelector("#board-csrf [name=csrfmiddlewaretoken]").value;
  var ADVICE_ENABLED = BOARD.adviceEnabled;
  var PANEL = document.getElementById("panel");
  var MASK = document.getElementById("panel-mask");
  var TOAST = document.getElementById("toast");
  var TOAST_MESSAGE = document.getElementById("toast-message");
  var TOAST_LIST = document.getElementById("toast-list");
  var TOAST_CLOSE = document.getElementById("toast-close");
  var TOAST_ACTION = document.getElementById("toast-action");
  var tbody = document.getElementById("board-tbody");
  var table = document.getElementById("board-table");

  // 安卓微信（X5）里 iframe 载入 PDF 走下载流程会弹系统「另存为」，预览改文字提示
  var WECHAT_ANDROID = /Android/i.test(navigator.userAgent) && /MicroMessenger/i.test(navigator.userAgent);

  // 与 CSS 卡片式布局共用 720px 断点：窄屏下行内编辑停用，编辑统一走侧边栏表单
  var NARROW = window.matchMedia("(max-width: 720px)");

  function pdfNote() {
    var note = document.createElement("div");
    note.className = "pdf-note";
    note.textContent = "微信内不支持 PDF 预览，请用电脑查看";
    return note;
  }

  // 附件预览区点击放大（共用浮层）。安卓微信里 PDF 已是文字提示，无内容可放大
  function bindPreviewZoom(preview) {
    if (preview._zoomBound || !window.zoomPreview) return;
    var img = preview.querySelector("img");
    var frame = preview.querySelector("iframe");
    if (!img && !frame) return;
    preview._zoomBound = true;
    preview.classList.add("zoomable");
    preview.tabIndex = 0;
    preview.setAttribute("role", "button");
    var name = img ? img.alt : (frame.getAttribute("title") || "");
    preview.setAttribute("aria-label", name ? "放大查看 " + name : "放大查看附件");
    // 内嵌 PDF 的阅读器会吞掉 Tab 与 Esc，iframe 不进原生 Tab 序列，键盘查看走放大层的新窗口入口
    if (frame) frame.tabIndex = -1;
    preview.addEventListener("keydown", function (e) {
      if (e.key !== "Enter" && e.key !== " ") return;
      e.preventDefault();
      preview.click();
    });
    preview.addEventListener("click", function () {
      var source = preview.querySelector("img") || preview.querySelector("iframe");
      if (!source) return;
      var src = source.tagName === "IFRAME" ? (source.src || source.dataset.src) : source.src;
      window.zoomPreview.open(function (box) {
        if (source.tagName === "IFRAME") {
          var f = document.createElement("iframe");
          f.src = src;
          f.tabIndex = -1;
          box.appendChild(f);
        } else {
          var i = document.createElement("img");
          i.src = src;
          box.appendChild(i);
        }
      }, {sourceUrl: src});
    });
  }

  function go(changes) {
    var params = new URLSearchParams(location.search);
    Object.keys(changes).forEach(function (key) {
      var value = changes[key];
      if (value === null || value === "") params.delete(key);
      else params.set(key, value);
    });
    location.search = params.toString();
  }

  function postJSON(url, payload) {
    return fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: {"Content-Type": "application/json", "X-CSRFToken": CSRF, "X-Requested-With": "fetch"},
      body: JSON.stringify(payload),
    });
  }

  // 一条普通提示 3 秒后消失。两条以上校验警告改成留存列表，读完再手动关闭。
  // 带操作按钮（如“怎么改”）的提示不自动消失，留出点击时间。
  // 播报区域始终在无障碍树内，只切可见性与内容，不用 hidden 包住文本
  function toast(message, action) {
    var items = (Array.isArray(message) ? message : [message]).filter(function (text) {
      return text !== undefined && text !== null && String(text).trim() !== "";
    });
    if (!items.length) return;
    clearTimeout(TOAST._timer);
    TOAST._timer = null;
    TOAST_MESSAGE.textContent = "";
    TOAST_LIST.textContent = "";
    TOAST_ACTION.textContent = "";
    TOAST_MESSAGE.hidden = true;
    TOAST_LIST.hidden = true;
    TOAST_ACTION.hidden = true;
    TOAST_CLOSE.hidden = true;
    TOAST.dataset.open = "true";
    if (items.length > 1) {
      TOAST_LIST.hidden = false;
      items.forEach(function (text) {
        var li = document.createElement("li");
        li.textContent = String(text);
        TOAST_LIST.appendChild(li);
      });
    } else {
      TOAST_MESSAGE.hidden = false;
      TOAST_MESSAGE.textContent = String(items[0]);
    }
    if (action) {
      var actionButton = document.createElement("button");
      actionButton.type = "button";
      actionButton.className = "toast-action";
      actionButton.textContent = action.label;
      actionButton.addEventListener("click", function () {
        closeToast();
        action.onClick();
      });
      TOAST_ACTION.appendChild(actionButton);
      TOAST_ACTION.hidden = false;
    }
    if (items.length > 1 || action) {
      TOAST_CLOSE.hidden = false;
    } else {
      TOAST._timer = setTimeout(closeToast, 3000);
    }
  }
  function closeToast() {
    clearTimeout(TOAST._timer);
    TOAST._timer = null;
    TOAST.dataset.open = "false";
    TOAST_MESSAGE.textContent = "";
    TOAST_LIST.textContent = "";
    TOAST_ACTION.textContent = "";
    TOAST_MESSAGE.hidden = true;
    TOAST_LIST.hidden = true;
    TOAST_ACTION.hidden = true;
    TOAST_CLOSE.hidden = true;
  }
  if (TOAST_CLOSE) TOAST_CLOSE.addEventListener("click", closeToast);

  /* ---------- 浮层通用：焦点循环与归还 ---------- */
  function focusableIn(root) {
    var nodes = root.querySelectorAll(
      'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), ' +
      'select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    );
    return Array.prototype.filter.call(nodes, function (el) {
      return el.getClientRects().length > 0;
    });
  }
  function trapTab(event, root) {
    if (event.key !== "Tab") return;
    var items = focusableIn(root);
    if (!items.length) {
      event.preventDefault();
      return;
    }
    var first = items[0];
    var last = items[items.length - 1];
    var atRoot = document.activeElement === root;
    var inside = root.contains(document.activeElement);
    if (event.shiftKey && (atRoot || !inside || document.activeElement === first)) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && (!inside || document.activeElement === last)) {
      event.preventDefault();
      first.focus();
    }
  }
  // 触发元素在操作后可能已被隐藏或移除（快速审核按钮、重渲染的单元格），退回行或空
  function restoreFocus(target, fallback) {
    var node = target && target.isConnected && target.getClientRects().length ? target : fallback;
    if (node && node.focus) node.focus({preventScroll: true});
  }

  /* ---------- 工具条与筛选 ---------- */
  var batchSelect = document.getElementById("batch-select");
  if (batchSelect) batchSelect.addEventListener("change", function () { go({batch: batchSelect.value}); });
  var batchStateSelect = document.getElementById("batch-state-select");
  if (batchStateSelect) batchStateSelect.addEventListener("change", function () {
    // 换状态筛选后当前批次可能不在结果里，交给服务端落到第一个匹配批次
    go({batch_state: batchStateSelect.value, batch: null});
  });
  var settlementSelect = document.getElementById("settlement-select");
  if (settlementSelect) settlementSelect.addEventListener("change", function () { go({settlement: settlementSelect.value}); });
  var categorySelect = document.getElementById("category-select");
  if (categorySelect) categorySelect.addEventListener("change", function () { go({category: categorySelect.value}); });
  var payerSelect = document.getElementById("payer-select");
  if (payerSelect) payerSelect.addEventListener("change", function () { go({payer: payerSelect.value}); });
  var searchForm = document.getElementById("search-form");
  if (searchForm) searchForm.addEventListener("submit", function (e) {
    e.preventDefault();
    go({q: document.getElementById("search-input").value.trim()});
  });
  var statusFilters = document.getElementById("status-filters");
  function activeStatusFilter() {
    var active = new URLSearchParams(location.search).get("status") || "";
    var known = [];
    if (statusFilters) {
      statusFilters.querySelectorAll("a").forEach(function (link) {
        known.push(link.dataset.status || "");
      });
    }
    return known.indexOf(active) === -1 ? "" : active;
  }
  var filtersToggle = document.getElementById("filters-toggle");
  if (filtersToggle) {
    var filtersCard = filtersToggle.closest(".board-card");
    // 默认组合（未归档）不计为活动筛选，窄屏筛选面板默认保持收起；与视图的令牌一致
    var BATCH_STATE_DEFAULT = "unarchived";
    function hasActiveFilters() {
      var selectActive = ["category-select", "payer-select", "settlement-select"].some(function (id) {
        var select = document.getElementById(id);
        return select && select.value !== "";
      });
      if (selectActive) return true;
      var batchStateSelect = document.getElementById("batch-state-select");
      if (batchStateSelect && batchStateSelect.value !== BATCH_STATE_DEFAULT) return true;
      var search = document.getElementById("search-input");
      return !!search && search.value.trim() !== "";
    }
    function setFiltersOpen(open) {
      filtersCard.classList.toggle("filters-open", open);
      filtersToggle.setAttribute("aria-expanded", open ? "true" : "false");
      filtersToggle.textContent = open ? "收起" : "筛选";
    }
    setFiltersOpen(hasActiveFilters());
    filtersToggle.addEventListener("click", function () {
      setFiltersOpen(!filtersCard.classList.contains("filters-open"));
    });
  }
  if (statusFilters) {
    var active = activeStatusFilter();
    statusFilters.querySelectorAll("a").forEach(function (link) {
      if ((link.dataset.status || "") === active) link.classList.add("active");
      link.href = "#" + (link.dataset.status || "");
      link.addEventListener("click", function (e) {
        e.preventDefault();
        go({status: link.dataset.status});
      });
    });
  }

  /* ---------- 侧边栏开关 ---------- */
  var panelOpener = null;
  var panelRequest = 0;
  function lockScroll() { document.documentElement.style.overflow = "hidden"; document.body.style.overflow = "hidden"; }
  function unlockScroll() { document.documentElement.style.overflow = ""; document.body.style.overflow = ""; }
  function closePanel() {
    panelRequest += 1;  // 丢弃仍在路上的加载，关掉后不再弹回
    if (PANEL.hidden) return;
    PANEL.hidden = true;
    MASK.hidden = true;
    PANEL.innerHTML = "";
    PANEL.setAttribute("aria-label", "条目详情");
    document.body.dataset.assistantPage = "board";
    unlockScroll();
    setBackdropInert(false);
    var opener = panelOpener;
    panelOpener = null;
    restoreFocus(opener, tbody && tbody.querySelector('tr[data-pk][tabindex="0"]'));
  }
  function showError(message) {
    var box = PANEL.querySelector("#panel-error");
    if (box) {
      box.textContent = message;
      box.hidden = false;
    } else {
      toast(message);
    }
  }
  // 校验警告旁的“怎么改”：打开该条目侧边栏并直接请求建议
  function adviceAction(tr) {
    if (!ADVICE_ENABLED) return null;
    return {
      label: "怎么改",
      onClick: function () {
        openPanel("/items/" + tr.dataset.pk + "/panel/", tr, true);
      },
    };
  }
  function openPanel(url, opener, focusAdvice) {
    var wasOpen = !PANEL.hidden;
    if (!wasOpen) panelOpener = opener || document.activeElement;
    var request = ++panelRequest;
    fetch(url, {credentials: "same-origin", headers: {"X-Requested-With": "fetch"}})
      .then(function (resp) {
        if (resp.ok) return resp.text();
        return resp.text().then(function (body) {
          var message = "加载侧边栏失败";
          try { message = JSON.parse(body).error || message; } catch (e) {}
          throw new Error(message);
        });
      })
      .then(function (html) {
        if (request !== panelRequest) return;
        PANEL.innerHTML = html;
        PANEL.hidden = false;
        var head = PANEL.querySelector(".panel-head b");
        PANEL.setAttribute("aria-label", head && head.textContent.trim() ? head.textContent.trim() : "条目详情");
        document.body.dataset.assistantPage = "item_panel";
        MASK.hidden = false;
        lockScroll();
        if (!wasOpen) setBackdropInert(true, [PANEL, MASK]);
        PANEL.querySelectorAll("iframe[data-src]").forEach(function (frame) {
          if (WECHAT_ANDROID) frame.replaceWith(pdfNote());
          else frame.src = frame.dataset.src;
        });
        PANEL.scrollTop = 0;
        PANEL.focus({preventScroll: true});
        initPanel(focusAdvice);
      })
      .catch(function (err) {
        if (request !== panelRequest) return;
        toast(err && err.message ? err.message : "加载侧边栏失败");
      });
  }
  MASK.addEventListener("click", closePanel);
  PANEL.addEventListener("keydown", function (e) { trapTab(e, PANEL); });
  // Esc 在文档级处理：焦点落在标题、正文这类不可聚焦区域时也能关掉浮层。
  // 共用确认框自己处理 Esc 并阻止后续监听，此处先让位
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Escape") return;
    if (!document.getElementById("confirm-modal").hidden) return;
    var zoom = document.getElementById("zoom-overlay");
    if (zoom && !zoom.hidden) return;  // 放大浮层自己关，不连带关面板
    if (REVIEW && !REVIEW.hidden) {
      e.preventDefault();
      closeReviewModal();
      return;
    }
    if (SETTLEMENT && !SETTLEMENT.hidden) {
      e.preventDefault();
      closeSettlementModal();
      return;
    }
    if (!PANEL.hidden) {
      e.preventDefault();
      closePanel();
    }
  });
  // 面板滚到顶时支持向下轻扫关闭。未到顶时手势留给面板自身滚动
  var touchStartY = null;
  PANEL.addEventListener("touchstart", function (e) {
    touchStartY = e.touches.length === 1 ? e.touches[0].clientY : null;
  }, {passive: true});
  PANEL.addEventListener("touchend", function (e) {
    if (touchStartY === null || PANEL.scrollTop > 4 || PANEL.hidden) return;
    if (e.changedTouches[0].clientY - touchStartY > 60) closePanel();
    touchStartY = null;
  }, {passive: true});
  var newBtn = document.getElementById("new-item-btn");
  if (newBtn) newBtn.addEventListener("click", function () {
    openPanel(BOARD.urls.itemCreate + '?group=' + encodeURIComponent(newBtn.dataset.group || "")
      + "&batch=" + encodeURIComponent(newBtn.dataset.batch || ""), newBtn);
  });

  /* ---------- 批次级操作确认：表单声明 data-confirm，提交前走共用确认框 ---------- */
  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      confirmDialog({
        title: form.dataset.confirmTitle,
        message: form.dataset.confirm,
        confirmLabel: form.dataset.confirmLabel
      }).then(function (confirmed) {
        // form.submit() 不触发 submit 事件，确认后不会再弹一次
        if (confirmed) form.submit();
      });
    });
  });

  /* ---------- 表格行交互：开侧边栏 / 删除 ---------- */
  if (tbody) tbody.addEventListener("click", function (e) {
    if (e.target.closest(".row-del, .drag-handle, .select-col, a, button, input, select")) return;
    if (!NARROW.matches && e.target.closest("td.editable")) return;  // 宽屏可编辑格交给行内编辑
    var tr = e.target.closest("tr[data-pk]");
    if (tr) openPanel("/items/" + tr.dataset.pk + "/panel/", tr);
  });
  if (tbody) tbody.addEventListener("click", function (e) {
    var quick = e.target.closest(".quick-review-btn");
    if (!quick) return;
    var tr = quick.closest("tr[data-pk]");
    if (tr) openReviewModal(tr, quick.dataset.quickStatus, quick);
  });
  if (tbody) tbody.addEventListener("click", function (e) {
    var del = e.target.closest(".row-del");
    if (!del) return;
    var tr = del.closest("tr");
    var message = "确定删除这条报销条目？删除后无法恢复，仅可在操作留痕中追溯。";
    if (tr.dataset.splitGroup) {
      message = "这是拆分组条目，将连同同组其余条目一并删除。删除后无法恢复，仅可在操作留痕中追溯。";
    }
    confirmDialog({
      title: "删除条目",
      message: message,
      confirmLabel: "删除",
      danger: true
    }).then(function (confirmed) {
      if (!confirmed) return;
      postJSON("/items/" + tr.dataset.pk + "/delete/", {})
        .then(function (resp) { return resp.json(); })
        .then(function (data) {
          if (data.ok) location.reload();
          else toast(data.error || "删除失败");
        })
        .catch(function () { toast("网络错误"); });
    });
  });

  /* ---------- 多选批量删除 ---------- */
  var selectAll = document.getElementById("select-all");
  var selectAllNarrow = document.getElementById("select-all-narrow");
  var bulkBar = document.getElementById("bulk-bar");
  var bulkCount = document.getElementById("bulk-count");
  var bulkDelete = document.getElementById("bulk-delete");
  var bulkCategory = document.getElementById("bulk-category");
  var bulkCategoryApply = document.getElementById("bulk-category-apply");
  var bulkApprove = document.getElementById("bulk-approve");
  var bulkComment = document.getElementById("bulk-review-comment");
  var bulkSettlement = document.getElementById("bulk-settlement");
  var bulkClear = document.getElementById("bulk-clear");
  var BATCH_NAME = BOARD.batchName;
  var BULK_REVIEW_RESULT = "bulk-review-result";
  var BULK_SETTLEMENT_RESULT = "bulk-settlement-result";

  // 批量审核结果在跳转刷新后展示：通过行已由服务端重算，跳过原因不随刷新丢失
  try {
    var savedReview = sessionStorage.getItem(BULK_REVIEW_RESULT);
    if (savedReview) {
      sessionStorage.removeItem(BULK_REVIEW_RESULT);
      toast(JSON.parse(savedReview));
    }
    var savedSettlement = sessionStorage.getItem(BULK_SETTLEMENT_RESULT);
    if (savedSettlement) {
      sessionStorage.removeItem(BULK_SETTLEMENT_RESULT);
      toast(savedSettlement);
    }
  } catch (e) {}

  function rowChecks() {
    return tbody ? Array.prototype.slice.call(tbody.querySelectorAll(".row-select")) : [];
  }
  function reviewSkipLine(entry) {
    return "《" + entry.title + "》未通过：" + entry.reason;
  }
  function selectedChecks() {
    return rowChecks().filter(function (cb) { return cb.checked; });
  }
  function rowFlag(cb, flag) {
    var tr = cb.closest("tr");
    return tr && tr.dataset[flag] === "1";
  }
  function chosenAll(chosen, flag) {
    return chosen.length > 0 && chosen.every(function (cb) { return rowFlag(cb, flag); });
  }
  function syncSelection() {
    var checks = rowChecks();
    var chosen = checks.filter(function (cb) { return cb.checked; });
    var reviewable = chosen.some(function (cb) { return rowFlag(cb, "reviewable"); });
    // 勾选列同时覆盖可删除、可审核与可结算的行，各动作按自己的权限收口，避免整批被服务端拒绝
    var deletable = chosenAll(chosen, "deletable");
    var editable = chosenAll(chosen, "editable");
    var settleable = chosenAll(chosen, "settleable");
    if (bulkCount) bulkCount.textContent = "已选 " + chosen.length + " 条";
    if (bulkBar) bulkBar.hidden = chosen.length === 0;
    if (bulkDelete) {
      bulkDelete.disabled = !deletable;
      bulkDelete.title = chosen.length && !deletable ? "选中的条目中有不可删除的行" : "";
    }
    if (bulkCategoryApply) {
      bulkCategoryApply.disabled = !editable;
      bulkCategoryApply.title = chosen.length && !editable ? "选中的条目中有不可修改的行" : "";
    }
    if (bulkApprove) bulkApprove.disabled = !reviewable;
    if (bulkSettlement) {
      bulkSettlement.disabled = !settleable;
      bulkSettlement.title = chosen.length && !settleable ? "选中的条目中有不可更新结算的行" : "";
    }
    if (selectAll) {
      selectAll.checked = checks.length > 0 && chosen.length === checks.length;
      selectAll.indeterminate = chosen.length > 0 && chosen.length < checks.length;
    }
    if (selectAllNarrow) {
      selectAllNarrow.textContent =
        checks.length > 0 && chosen.length === checks.length ? "取消全选" : "全选";
    }
  }
  function setAllSelected(checked) {
    rowChecks().forEach(function (cb) { cb.checked = checked; });
    syncSelection();
  }
  if (tbody) tbody.addEventListener("change", function (e) {
    if (!e.target.classList.contains("row-select")) return;
    var tr = e.target.closest("tr");
    var group = tr && tr.dataset.splitGroup;
    if (group) {
      // 勾选组内任一行即整组选中，批量删除按整组执行
      rowChecks().forEach(function (cb) {
        var other = cb.closest("tr");
        if (other && other.dataset.splitGroup === group) cb.checked = e.target.checked;
      });
    }
    syncSelection();
  });
  if (selectAll) selectAll.addEventListener("change", function () {
    setAllSelected(selectAll.checked);
  });
  if (selectAllNarrow) selectAllNarrow.addEventListener("click", function () {
    var checks = rowChecks();
    setAllSelected(!(checks.length > 0 && selectedChecks().length === checks.length));
  });
  if (bulkClear) bulkClear.addEventListener("click", function () { setAllSelected(false); });
  if (bulkCategoryApply) bulkCategoryApply.addEventListener("click", function () {
    var ids = selectedChecks().map(function (cb) { return parseInt(cb.value, 10); });
    var category = bulkCategory ? bulkCategory.value : "";
    if (!ids.length) return;
    if (!category) { toast("请选择目标类别"); return; }
    postJSON(BOARD.urls.itemBulkCategory, {ids: ids, category: Number(category)})
      .then(function (resp) {
        return resp.json().then(function (data) {
          return {ok: resp.ok && data.ok, error: data.error};
        });
      })
      .then(function (result) {
        if (result.ok) location.reload();
        else toast(result.error || "改类别失败");
      })
      .catch(function () { toast("网络错误"); });
  });
  if (bulkApprove) bulkApprove.addEventListener("click", function () {
    var ids = selectedChecks().map(function (cb) { return parseInt(cb.value, 10); });
    var comment = bulkComment ? bulkComment.value.trim() : "";
    if (!ids.length) return;
    if (!comment) { toast("请填写审核批语"); if (bulkComment) bulkComment.focus(); return; }
    bulkApprove.disabled = true;
    postJSON(BOARD.urls.itemBulkReview, {ids: ids, comment: comment})
      .then(function (resp) {
        return resp.json().then(function (data) {
          return {ok: resp.ok && data.ok, data: data};
        });
      })
      .then(function (result) {
        if (!result.ok) {
          var lines = [result.data.error || "批量审核失败"];
          (result.data.skipped || []).forEach(function (entry) {
            lines.push(reviewSkipLine(entry));
          });
          toast(lines);
          bulkApprove.disabled = false;
          return;
        }
        var skipped = (result.data.skipped || []).map(reviewSkipLine);
        if (skipped.length) {
          skipped.unshift("已通过 " + result.data.approved + " 条，跳过 " + skipped.length + " 条");
          try { sessionStorage.setItem(BULK_REVIEW_RESULT, JSON.stringify(skipped)); } catch (e) {}
        }
        location.reload();
      })
      .catch(function () { toast("网络错误"); bulkApprove.disabled = false; });
  });
  if (bulkDelete) bulkDelete.addEventListener("click", function () {
    var chosen = selectedChecks();
    var ids = chosen.map(function (cb) { return parseInt(cb.value, 10); });
    if (!ids.length) return;
    var hasSplit = chosen.some(function (cb) {
      var tr = cb.closest("tr");
      return tr && tr.dataset.splitGroup;
    });
    var message = "确定删除已选 " + ids.length + " 条？批次「" + BATCH_NAME
      + "」中的条目删除后无法恢复，仅可在操作留痕中追溯。";
    if (hasSplit) message = "勾选的拆分组条目会连同同组其余条目一并删除。" + message;
    confirmDialog({
      title: "批量删除",
      message: message,
      confirmLabel: "删除",
      danger: true
    }).then(function (confirmed) {
      if (!confirmed) return;
      postJSON(BOARD.urls.itemBulkDelete, {ids: ids})
        .then(function (resp) {
          return resp.json().then(function (data) {
            return {ok: resp.ok && data.ok, error: data.error};
          });
        })
        .then(function (result) {
          if (result.ok) location.reload();
          else toast(result.error || "删除失败");
        })
        .catch(function () { toast("网络错误"); });
    });
  });

  /* ---------- 行内编辑 ---------- */
  function inlineSelect(field) {
    return document.getElementById("inline-selects").content.querySelector('select[data-field="' + field + '"]');
  }
  function optionText(field, value) {
    var select = inlineSelect(field);
    var option = select && select.querySelector('option[value="' + value + '"]');
    return option ? option.textContent : value;
  }
  function titleText(cell) {
    var span = cell && cell.querySelector(".title-text");
    return (span ? span.textContent : (cell ? cell.textContent : "")).trim();
  }
  function setTitleText(cell, value) {
    var span = cell.querySelector(".title-text");
    if (span) span.textContent = value;
    else cell.textContent = value;
  }
  function cellSortText(cell) {
    if (!cell) return "";
    return cell.classList.contains("cell-title") ? titleText(cell) : cell.textContent.trim();
  }
  function renderBadge(cell, value, field) {
    field = field || "status";
    var badge = document.createElement("span");
    badge.className = "badge " + (field === "settlement" ? "settlement " : "") + value;
    badge.textContent = optionText(field, value);
    cell.textContent = "";
    cell.appendChild(badge);
  }
  function renderCell(cell, tr, field, newValue) {
    if (newValue === undefined) {  // 取消编辑：按行数据回填
      if (field === "category") cell.textContent = optionText("category", tr.dataset.categoryId);
      else if (field === "status") renderBadge(cell, tr.dataset.status);
      else if (field === "settlement") cell.innerHTML = cell.dataset.originalHtml || "";
      else if (field === "payer") { cell.textContent = tr.dataset.payerName; cell.title = cell.textContent; }  // 封顶后 title 提示是全名入口
      else if (field === "title") setTitleText(cell, cell.dataset.original || "");
      else cell.textContent = cell.dataset.original || "";
      setRoving(cell);  // 编辑器已移除，Tab 位还给单元格
      return;
    }
    if (field === "status") {
      renderBadge(cell, newValue);
      tr.dataset.status = newValue;
    } else if (field === "settlement") {
      renderBadge(cell, newValue, "settlement");
      tr.dataset.settlement = newValue;
    } else if (field === "payer") {
      cell.textContent = optionText("payer", newValue);
      cell.title = cell.textContent;  // 封顶后 title 提示是全名入口
      tr.dataset.ownerId = newValue;
      tr.dataset.payerName = cell.textContent;
      tr.dataset.payerKey = cell.textContent + "|" + newValue;
    } else {
      if (field === "title") setTitleText(cell, newValue);
      else cell.textContent = newValue;
    }
    setRoving(cell);  // 编辑器已移除，Tab 位还给单元格
  }

  function reorderFullList(fullOrder, visibleOrder, moved) {
    // 把当前页的拖拽结果映射回全量序列。visibleOrder 在行移入 DOM 之后收集，
    // moved 的新位置已知，锚点恒取其后第一个可见行；分页时当前页只有该类别
    // 的一部分，全量序列由服务端提供。
    if (!fullOrder || !fullOrder.length) return visibleOrder;
    var rest = fullOrder.filter(function (pk) { return pk !== moved.pk; });
    var anchorIndex = visibleOrder.indexOf(moved.pk) + 1;
    var anchor = visibleOrder[anchorIndex];
    if (anchor === undefined) return rest.concat([moved.pk]);
    var target = rest.indexOf(anchor);
    if (target < 0) return rest.concat([moved.pk]);
    return rest.slice(0, target).concat([moved.pk], rest.slice(target));
  }

  function currentBoardFilters() {
    var params = new URLSearchParams(location.search);
    var filters = {};
    ["status", "category", "payer", "q", "settlement"].forEach(function (key) {
      var value = params.get(key);
      if (value) filters[key] = value;
    });
    return filters;
  }

  function applyBoardData(data) {
    var summary = data.summary || {};
    document.querySelectorAll("[data-summary]").forEach(function (node) {
      var value = summary[node.dataset.summary];
      if (value === undefined || value === null) return;
      node.textContent = value;
    });
    var filtered = !!summary.filtered;
    document.querySelectorAll('[data-when="filtered"]').forEach(function (node) { node.hidden = !filtered; });
    document.querySelectorAll('[data-when="unfiltered"]').forEach(function (node) { node.hidden = filtered; });
    var seqByPk = data.seq_by_pk || {};
    document.querySelectorAll("#board-tbody tr[data-pk]").forEach(function (row) {
      var cell = row.querySelector("td.seq");
      if (!cell) return;
      var seq = seqByPk[row.dataset.pk];
      cell.textContent = seq === undefined || seq === null ? "—" : String(seq);
    });
  }

  function startEdit(cell) {
    var tr = cell.closest("tr");
    var field = cell.dataset.field;
    var editor;
    if (field === "title") {
      editor = document.createElement("input");
      editor.type = "text";
      editor.maxLength = 200;
      editor.value = titleText(cell);
    } else if (field === "actual_amount" || field === "invoice_amount") {
      editor = document.createElement("input");
      editor.type = "number";
      editor.step = "0.01";
      editor.value = cell.textContent.trim();
    } else {
      editor = inlineSelect(field).cloneNode(true);
      editor.value = field === "category" ? tr.dataset.categoryId
        : field === "status" ? tr.dataset.status
        : field === "settlement" ? tr.dataset.settlement
        : tr.dataset.ownerId;
    }
    editor.className = "inline-editor";
    var titleSpan = field === "title" ? cell.querySelector(".title-text") : null;
    if (titleSpan) {
      titleSpan.textContent = "";
      titleSpan.appendChild(editor);
    } else {
      cell.textContent = "";
      cell.appendChild(editor);
    }
    editor.focus();
    if (editor.select) editor.select();

    var done = false;
    function restore() {
      done = true;
      renderCell(cell, tr, field);
    }
    function save() {
      if (done) return;
      done = true;
      if (field === "status" || field === "settlement") {
        // 状态与结算变更经弹窗收集批语/日期/原因，不能直接保存
        renderCell(cell, tr, field);
        return;
      }
      var value = editor.value;
      postJSON("/items/" + tr.dataset.pk + "/field/", {field: field, value: value, context: currentBoardFilters()})
        .then(function (resp) { return resp.json().then(function (data) { return {ok: resp.ok, data: data}; }); })
        .then(function (result) {
          if (!result.ok || !result.data.ok) {
            toast(result.data.error || "保存失败");
            renderCell(cell, tr, field);
            return;
          }
          if (field === "category") { location.reload(); return; }
          // 金额回填服务端量化后的标准值，与刷新后模板输出一致
          renderCell(cell, tr, field, result.data.value !== undefined ? result.data.value : value);
          applyBoardData(result.data);
          if (result.data.warnings && result.data.warnings.length) {
            toast(result.data.warnings, adviceAction(tr));
          }
        })
        .catch(function () {
          toast("网络错误");
          renderCell(cell, tr, field);
        });
    }
    editor.addEventListener("keydown", function (e) {
      if (e.key === "Enter") {
        e.preventDefault();
        save();
        cell.focus({preventScroll: true});
      }
      if (e.key === "Escape") {
        e.preventDefault();
        restore();
        cell.focus({preventScroll: true});
      }
    });
    editor.addEventListener("blur", save);
    if (field === "status") {
      editor.addEventListener("change", function () {
        if (done || editor.value === tr.dataset.status) return;
        done = true;
        var value = editor.value;
        renderCell(cell, tr, field);  // 先恢复原值，取消弹窗时无需回滚
        openReviewModal(tr, value, cell);
      });
    } else if (field === "settlement") {
      editor.addEventListener("change", function () {
        if (done || editor.value === tr.dataset.settlement) return;
        done = true;
        renderCell(cell, tr, field);
        openSettlementModal(tr, editor.value, cell);
      });
    }
  }
  function prepareEdit(cell) {
    var field = cell.dataset.field;
    if (field === "title" || field === "actual_amount" || field === "invoice_amount") {
      cell.dataset.original = field === "title" ? titleText(cell) : cell.textContent.trim();
    } else if (field === "settlement") {
      cell.dataset.originalHtml = cell.innerHTML;  // 徽标外还带日期后缀，取消时整体还原
    }
  }
  if (tbody) tbody.addEventListener("click", function (e) {
    if (NARROW.matches) return;  // 窄屏卡片模式：点击统一开侧边栏，编辑走侧边栏表单
    var cell = e.target.closest("td.editable");
    if (!cell || cell.querySelector(".inline-editor")) return;
    prepareEdit(cell);
    startEdit(cell);
  });

  /* ---------- 表格键盘导航：行与单元格共用一个 Tab 位，方向键移动，回车进入 ---------- */
  var roving = null;
  function setRoving(el) {
    if (!el || el === roving) return;
    if (roving && roving.isConnected && roving !== el) roving.tabIndex = -1;
    el.tabIndex = 0;
    roving = el;
  }
  function cellFocusStops(td) {
    if (td.getClientRects().length === 0) return [];  // 窄屏隐藏的拖拽列等不参与导航
    var controls = td.querySelectorAll("button, input, a[href], select, textarea");
    // 隐藏的控件（桌面隐藏的快捷审核、窄屏隐藏的行内删除）不能作为落点，focus() 对它们无效
    var visible = Array.prototype.filter.call(controls, function (el) {
      return el.getClientRects().length > 0;
    });
    return visible.length ? visible : [td];
  }
  function rowFocusStops(tr) {
    var stops = [];
    Array.prototype.forEach.call(tr.cells, function (td) {
      cellFocusStops(td).forEach(function (el) { stops.push(el); });
    });
    return stops;
  }
  function focusCell(td) {
    if (!td) return false;
    var stops = cellFocusStops(td);
    if (!stops.length) return false;
    stops[0].focus();
    return true;
  }
  if (tbody) {
    Array.prototype.forEach.call(
      tbody.querySelectorAll("tr[data-pk], tr[data-pk] td, tr[data-pk] button, tr[data-pk] input"),
      function (el) { el.tabIndex = -1; }
    );
    var firstRow = tbody.querySelector("tr[data-pk]");
    if (firstRow) setRoving(firstRow);
    tbody.addEventListener("focusin", function (e) {
      if (e.target.closest && e.target.closest("tr[data-pk]")) setRoving(e.target);
    });
    tbody.addEventListener("keydown", function (e) {
      var el = e.target;
      var tr = el.closest ? el.closest("tr[data-pk]") : null;
      if (!tr) return;
      if (el !== tr && el.closest(".inline-editor")) return;  // 编辑器内的方向键与回车交给编辑器
      var td = el.tagName === "TD" ? el : el.closest("td");
      if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
        var stops = rowFocusStops(tr);
        if (!stops.length) return;
        e.preventDefault();
        if (el === tr) {
          (e.key === "ArrowRight" ? stops[0] : stops[stops.length - 1]).focus();
          return;
        }
        var next = stops[stops.indexOf(el) + (e.key === "ArrowRight" ? 1 : -1)];
        if (next) next.focus();
        return;
      }
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        var sibling = e.key === "ArrowDown" ? tr.nextElementSibling : tr.previousElementSibling;
        while (sibling && !sibling.matches("tr[data-pk]")) {
          sibling = e.key === "ArrowDown" ? sibling.nextElementSibling : sibling.previousElementSibling;
        }
        if (!sibling) return;
        e.preventDefault();
        if (!focusCell(sibling.cells[Math.min(td ? td.cellIndex : 0, sibling.cells.length - 1)])) {
          sibling.focus();  // 目标列在窄屏被隐藏时退回整行
        }
        return;
      }
      if (e.key === "Home" || e.key === "End") {
        var rowStops = rowFocusStops(tr);
        if (!rowStops.length) return;
        e.preventDefault();
        (e.key === "Home" ? rowStops[0] : rowStops[rowStops.length - 1]).focus();
        return;
      }
      if (e.key === "Enter") {
        if (el === tr) {
          e.preventDefault();
          openPanel("/items/" + tr.dataset.pk + "/panel/", tr);
          return;
        }
        if (el.tagName === "TD") {
          e.preventDefault();
          if (!NARROW.matches && el.classList.contains("editable") && el.dataset.field
              && !el.querySelector(".inline-editor")) {
            prepareEdit(el);
            startEdit(el);
          } else if (!el.querySelector(".inline-editor")) {
            openPanel("/items/" + tr.dataset.pk + "/panel/", tr);
          }
        }
      }
    });
  }

  /* ---------- 审核批语弹窗（状态变更必填） ---------- */
  var REVIEW = document.getElementById("review-modal");
  var REVIEW_TITLE = document.getElementById("review-title");
  var REVIEW_CONTEXT = document.getElementById("review-context");
  var REVIEW_COMMENT = document.getElementById("review-comment");
  var REVIEW_ERROR = document.getElementById("review-error");
  var REVIEW_CONFIRM = document.getElementById("review-confirm");
  var REVIEW_GROUP_ROW = document.getElementById("review-group-row");
  var REVIEW_APPLY_GROUP = document.getElementById("review-apply-group");
  var REVIEW_GROUP_COUNT = document.getElementById("review-group-count");
  var reviewPending = null;

  var reviewOpener = null;

  function openReviewModal(tr, value, opener) {
    reviewPending = {tr: tr, value: value};
    reviewOpener = opener || document.activeElement;
    REVIEW_TITLE.textContent = "标记为" + optionText("status", value);
    var title = tr.querySelector("td.cell-title");
    var payer = tr.querySelector("td.cell-payer");
    REVIEW_CONTEXT.textContent = [
      title ? titleText(title) : "",
      payer ? payer.textContent.trim() : "",
    ].filter(Boolean).join(" · ");
    var splitCount = parseInt(tr.dataset.splitCount || "0", 10);
    REVIEW_GROUP_ROW.hidden = !(splitCount > 0);
    REVIEW_GROUP_COUNT.textContent = splitCount;
    REVIEW_APPLY_GROUP.checked = true;
    REVIEW_COMMENT.value = "";
    REVIEW_ERROR.hidden = true;
    REVIEW_CONFIRM.disabled = false;
    REVIEW.hidden = false;
    setBackdropInert(true, [REVIEW]);
    REVIEW_COMMENT.focus();
  }
  function closeReviewModal() {
    if (REVIEW.hidden) return;
    var fallback = reviewPending && reviewPending.tr;
    REVIEW.hidden = true;
    reviewPending = null;
    setBackdropInert(false);
    var opener = reviewOpener;
    reviewOpener = null;
    restoreFocus(opener, fallback);
  }
  function syncQuickReview(tr) {
    var box = tr.querySelector(".quick-review");
    if (box) box.hidden = true;
  }
  document.getElementById("review-cancel").addEventListener("click", closeReviewModal);
  REVIEW.addEventListener("click", function (e) { if (e.target === REVIEW) closeReviewModal(); });
  REVIEW.addEventListener("keydown", function (e) { trapTab(e, REVIEW); });
  document.getElementById("review-form").addEventListener("submit", function (e) {
    e.preventDefault();
    if (!reviewPending) return;
    var comment = REVIEW_COMMENT.value.trim();
    if (!comment) {
      REVIEW_ERROR.textContent = "请填写审核批语";
      REVIEW_ERROR.hidden = false;
      REVIEW_COMMENT.focus();
      return;
    }
    var pending = reviewPending;
    var applyGroup = !REVIEW_GROUP_ROW.hidden && REVIEW_APPLY_GROUP.checked;
    pending.applyGroup = applyGroup;
    REVIEW_CONFIRM.disabled = true;
    postJSON("/items/" + pending.tr.dataset.pk + "/field/",
             {field: "status", value: pending.value, comment: comment,
              apply_group: applyGroup ? "1" : "", context: currentBoardFilters()})
      .then(function (resp) { return resp.json().then(function (data) { return {ok: resp.ok, data: data}; }); })
      .then(function (result) {
        if (!result.ok || !result.data.ok) {
          var message = result.data.error || "保存失败";
          if (reviewPending === pending) {
            REVIEW_ERROR.textContent = message;
            REVIEW_ERROR.hidden = false;
            REVIEW_CONFIRM.disabled = false;
          } else {
            toast(message);
          }
          return;
        }
        renderBadge(pending.tr.querySelector("td.cell-status"), pending.value);
        pending.tr.dataset.status = pending.value;
        syncQuickReview(pending.tr);
        applyBoardData(result.data);
        if (pending.applyGroup) {
          closeReviewModal();
          location.reload();
          return;
        }
        if (reviewPending === pending) closeReviewModal();
        if (result.data.warnings && result.data.warnings.length) {
          toast(result.data.warnings, adviceAction(pending.tr));
        }
      })
      .catch(function () {
        if (reviewPending === pending) {
          REVIEW_ERROR.textContent = "网络错误";
          REVIEW_ERROR.hidden = false;
          REVIEW_CONFIRM.disabled = false;
        } else {
          toast("网络错误");
        }
      });
  });

  /* ---------- 结算弹窗（管理员，确认到账/财务退回/不再上报） ---------- */
  var SETTLEMENT = document.getElementById("settlement-modal");
  var SETTLEMENT_TITLE = document.getElementById("settlement-title");
  var SETTLEMENT_STATUS = document.getElementById("settlement-status");
  var SETTLEMENT_DATE_ROW = document.getElementById("settlement-date-row");
  var SETTLEMENT_DATE = document.getElementById("settlement-paid-on");
  var SETTLEMENT_REASON_ROW = document.getElementById("settlement-reason-row");
  var SETTLEMENT_REASON = document.getElementById("settlement-reason");
  var SETTLEMENT_ERROR = document.getElementById("settlement-error");
  var SETTLEMENT_CONFIRM = document.getElementById("settlement-confirm");
  var SETTLEMENT_CONTEXT = document.getElementById("settlement-context");
  var SETTLEMENT_GROUP_ROW = document.getElementById("settlement-group-row");
  var SETTLEMENT_APPLY_GROUP = document.getElementById("settlement-apply-group");
  var SETTLEMENT_GROUP_COUNT = document.getElementById("settlement-group-count");
  var settlementRow = null;
  var settlementBulkIds = null;
  var settlementOpener = null;

  function syncSettlementFields() {
    var value = SETTLEMENT_STATUS.value;
    SETTLEMENT_DATE_ROW.hidden = value !== "paid";
    SETTLEMENT_DATE.hidden = value !== "paid";
    SETTLEMENT_REASON_ROW.hidden = value !== "returned" && value !== "dropped";
    SETTLEMENT_REASON.hidden = SETTLEMENT_REASON_ROW.hidden;
  }
  function openSettlementModal(tr, value, opener) {
    settlementRow = tr;
    settlementBulkIds = null;
    settlementOpener = opener || document.activeElement;
    SETTLEMENT_TITLE.textContent = "更新结算";
    SETTLEMENT_CONFIRM.textContent = "保存";
    SETTLEMENT_STATUS.value = value;
    SETTLEMENT_DATE.value = "";
    SETTLEMENT_REASON.value = "";
    var title = tr.querySelector("td.cell-title");
    var payer = tr.querySelector("td.cell-payer");
    SETTLEMENT_CONTEXT.textContent = [
      title ? titleText(title) : "",
      payer ? payer.textContent.trim() : "",
    ].filter(Boolean).join(" · ");
    var splitCount = parseInt(tr.dataset.splitCount || "0", 10);
    SETTLEMENT_GROUP_ROW.hidden = !(splitCount > 0);
    SETTLEMENT_GROUP_COUNT.textContent = splitCount;
    SETTLEMENT_APPLY_GROUP.checked = true;
    SETTLEMENT_ERROR.hidden = true;
    SETTLEMENT_CONFIRM.disabled = false;
    syncSettlementFields();
    SETTLEMENT.hidden = false;
    setBackdropInert(true, [SETTLEMENT]);
    // 到账日期与原因按结算状态显隐，未到账时两者都不可见，回落到始终可见的状态选择
    var initial = SETTLEMENT_STATUS;
    if (SETTLEMENT_STATUS.value === "paid") initial = SETTLEMENT_DATE;
    else if (SETTLEMENT_STATUS.value === "returned" || SETTLEMENT_STATUS.value === "dropped") initial = SETTLEMENT_REASON;
    initial.focus();
    if (!SETTLEMENT.contains(document.activeElement)) SETTLEMENT_STATUS.focus();
  }
  function bulkSettlementTargetCount(checks) {
    var seenGroups = {};
    var count = 0;
    checks.forEach(function (cb) {
      var tr = cb.closest("tr");
      var group = tr && tr.dataset.splitGroup;
      if (group) {
        if (seenGroups[group]) return;
        seenGroups[group] = true;
        count += 1 + parseInt(tr.dataset.splitCount || "0", 10);
      } else {
        count += 1;
      }
    });
    return count;
  }
  function openBulkSettlementModal(checks, opener) {
    settlementRow = null;
    settlementBulkIds = checks.map(function (cb) { return parseInt(cb.value, 10); });
    settlementOpener = opener || document.activeElement;
    var selected = checks.length;
    var targets = bulkSettlementTargetCount(checks);
    SETTLEMENT_TITLE.textContent = "批量更新结算";
    SETTLEMENT_CONTEXT.textContent = "已选 " + selected + " 条，将更新 " + targets + " 条"
      + (targets > selected ? "（含拆分组同组条目）" : "");
    SETTLEMENT_CONFIRM.textContent = "更新 " + targets + " 条";
    SETTLEMENT_GROUP_ROW.hidden = true;
    SETTLEMENT_APPLY_GROUP.checked = false;
    SETTLEMENT_STATUS.value = "";
    SETTLEMENT_DATE.value = "";
    SETTLEMENT_REASON.value = "";
    SETTLEMENT_ERROR.hidden = true;
    SETTLEMENT_CONFIRM.disabled = false;
    syncSettlementFields();
    SETTLEMENT.hidden = false;
    setBackdropInert(true, [SETTLEMENT]);
    SETTLEMENT_STATUS.focus();
  }
  function closeSettlementModal() {
    if (SETTLEMENT.hidden) return;
    var fallback = settlementRow;
    SETTLEMENT.hidden = true;
    settlementRow = null;
    settlementBulkIds = null;
    setBackdropInert(false);
    var opener = settlementOpener;
    settlementOpener = null;
    restoreFocus(opener, fallback);
  }
  if (SETTLEMENT) {
    SETTLEMENT_STATUS.addEventListener("change", syncSettlementFields);
    document.getElementById("settlement-cancel").addEventListener("click", closeSettlementModal);
    SETTLEMENT.addEventListener("click", function (e) { if (e.target === SETTLEMENT) closeSettlementModal(); });
    SETTLEMENT.addEventListener("keydown", function (e) { trapTab(e, SETTLEMENT); });
    if (bulkSettlement) bulkSettlement.addEventListener("click", function () {
      var checks = selectedChecks();
      if (!checks.length) return;
      openBulkSettlementModal(checks, bulkSettlement);
    });
    document.getElementById("settlement-form").addEventListener("submit", function (e) {
      e.preventDefault();
      if (!settlementRow && !settlementBulkIds) return;
      var status = SETTLEMENT_STATUS.value;
      if (!status) {
        SETTLEMENT_ERROR.textContent = "请选择结算状态";
        SETTLEMENT_ERROR.hidden = false;
        SETTLEMENT_STATUS.focus();
        return;
      }
      if (settlementBulkIds) {
        var payload = {ids: settlementBulkIds, status: status};
        if (status === "paid") payload.paid_on = SETTLEMENT_DATE.value;
        if (status === "returned" || status === "dropped") payload.reason = SETTLEMENT_REASON.value.trim();
        SETTLEMENT_CONFIRM.disabled = true;
        postJSON(BOARD.urls.itemBulkSettlement, payload)
          .then(function (resp) {
            return resp.json().then(function (body) {
              return {ok: resp.ok && body.ok, data: body};
            });
          })
          .then(function (result) {
            if (!result.ok) {
              SETTLEMENT_ERROR.textContent = result.data.error || "保存失败";
              SETTLEMENT_ERROR.hidden = false;
              SETTLEMENT_CONFIRM.disabled = false;
              return;
            }
            var message = "已更新 " + result.data.updated + " 条";
            if (result.data.archived) message += "，批次已自动归档";
            try { sessionStorage.setItem(BULK_SETTLEMENT_RESULT, message); } catch (err) {}
            closeSettlementModal();
            location.reload();
          })
          .catch(function () {
            SETTLEMENT_ERROR.textContent = "网络错误";
            SETTLEMENT_ERROR.hidden = false;
            SETTLEMENT_CONFIRM.disabled = false;
          });
        return;
      }
      var data = new FormData();
      data.append("status", status);
      if (status === "paid") data.append("paid_on", SETTLEMENT_DATE.value);
      if (status === "returned" || status === "dropped") data.append("reason", SETTLEMENT_REASON.value.trim());
      if (!SETTLEMENT_GROUP_ROW.hidden && SETTLEMENT_APPLY_GROUP.checked) data.append("apply_group", "1");
      SETTLEMENT_CONFIRM.disabled = true;
      var row = settlementRow;
      fetch("/items/" + row.dataset.pk + "/settlement/", {
        method: "POST",
        credentials: "same-origin",
        headers: {"X-CSRFToken": CSRF, "X-Requested-With": "fetch"},
        body: data,
      })
        .then(function (resp) { return resp.json().then(function (body) { return {ok: resp.ok, data: body}; }); })
        .then(function (result) {
          if (!result.ok || !result.data.ok) {
            SETTLEMENT_ERROR.textContent = result.data.error || "保存失败";
            SETTLEMENT_ERROR.hidden = false;
            SETTLEMENT_CONFIRM.disabled = false;
            return;
          }
          closeSettlementModal();
          location.reload();  // 结清会触发自动归档并改变批次进度
        })
        .catch(function () {
          SETTLEMENT_ERROR.textContent = "网络错误";
          SETTLEMENT_ERROR.hidden = false;
          SETTLEMENT_CONFIRM.disabled = false;
        });
    });
  }

  /* ---------- 拖拽调序（staff，限类别内） ---------- */
  var dragRow = null;
  if (tbody) tbody.querySelectorAll(".drag-handle").forEach(function (handle) {
    handle.draggable = true;
    handle.addEventListener("dragstart", function (e) {
      dragRow = handle.closest("tr");
      dragRow.classList.add("dragging");
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("text/plain", dragRow.dataset.pk);
    });
    handle.addEventListener("dragend", function () {
      if (dragRow) dragRow.classList.remove("dragging");
      dragRow = null;
    });
  });
  if (tbody) tbody.addEventListener("dragover", function (e) {
    if (!dragRow) return;
    var row = e.target.closest("tr[data-pk]");
    if (!row || row === dragRow || row.dataset.categoryId !== dragRow.dataset.categoryId
        || row.dataset.payerKey !== dragRow.dataset.payerKey) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
  });
  if (tbody) tbody.addEventListener("drop", function (e) {
    if (!dragRow) return;
    var row = e.target.closest("tr[data-pk]");
    if (!row || row === dragRow || row.dataset.categoryId !== dragRow.dataset.categoryId
        || row.dataset.payerKey !== dragRow.dataset.payerKey) return;
    e.preventDefault();
    var categoryId = row.dataset.categoryId;
    var rect = row.getBoundingClientRect();
    var insertBefore = e.clientY < rect.top + rect.height / 2;
    dragRow.remove();
    tbody.insertBefore(dragRow, insertBefore ? row : row.nextSibling);
    // 服务端要求 order 覆盖该类别下全部条目；分页时当前页只有一部分，
    // 用页面注入的该类全量 id 序列计算新顺序（未在页内的行保持相对位置）
    var visibleOrder = Array.prototype.map.call(
      tbody.querySelectorAll('tr[data-category-id="' + categoryId + '"][data-pk]'),
      function (tr) { return Number(tr.dataset.pk); }
    );
    var fullOrder = (BOARD.categoryOrder && BOARD.categoryOrder[categoryId]) || visibleOrder;
    var moved = {pk: Number(dragRow.dataset.pk)};
    var order = reorderFullList(fullOrder, visibleOrder, moved);
    if (!order) return;
    postJSON("/items/reorder/", {category: Number(categoryId), order: order})
      .then(function (resp) { return resp.json().then(function (data) { return {ok: resp.ok, data: data}; }); })
      .then(function (result) {
        if (result.ok && result.data.ok) location.reload();
        else toast(result.data.error || "调序失败");
      })
      .catch(function () { toast("网络错误"); });
  });

  /* ---------- 客户端列排序（纯查看，不影响 position） ---------- */
  /* 服务端渲染顺序即权威顺序（拖拽/改类别后 location.reload，行内保存后同步），还原时按此顺序回放 */
  var canonicalRows = tbody ? Array.prototype.slice.call(tbody.querySelectorAll("tr[data-pk]")) : [];

  function applyColumnSort(th, dir) {
    var index = th.cellIndex;
    var numeric = th.classList.contains("num");
    var rows = Array.prototype.slice.call(tbody.querySelectorAll("tr[data-pk]"));
    if (dir === "") {
      rows = canonicalRows.slice();
    } else {
      rows.sort(function (a, b) {
        var cellA = cellSortText(a.cells[index]);
        var cellB = cellSortText(b.cells[index]);
        var result;
        if (numeric) {
          var numA = parseFloat(cellA);
          var numB = parseFloat(cellB);
          if (isNaN(numA) && isNaN(numB)) result = 0;
          else if (isNaN(numA)) result = 1;  // 序号为占位短横（待审/退回）的行同 Excel 空值，升降序恒排最后
          else if (isNaN(numB)) result = -1;
          else result = dir === "asc" ? numA - numB : numB - numA;
        } else {
          result = cellA.localeCompare(cellB, "zh-Hans-CN");
          if (dir === "desc") result = -result;
        }
        return result;
      });
    }
    rows.forEach(function (row) { tbody.appendChild(row); });
  }
  if (table) {
    table.querySelectorAll("th.sortable").forEach(function (th) {
      th.addEventListener("click", function () {
        var nextDir = th.dataset.dir === "asc" ? "desc" : (th.dataset.dir === "desc" ? "" : "asc");
        table.querySelectorAll("th.sortable").forEach(function (other) { delete other.dataset.dir; });
        if (nextDir) th.dataset.dir = nextDir;
        applyColumnSort(th, nextDir);
      });
    });
  }

  /* ---------- 侧边栏内容：表单 fetch 提交、附件卡片、对账 ---------- */
  var KINDS = {
    invoice: {
      prefix: "new_invoice", fields: [
        {role: "amount", label: "发票金额", type: "number"},
        {role: "invoice_no", label: "发票号码", type: "text"}
      ],
      suggestions: [{role: "amount", key: "invoice_amount"}, {role: "invoice_no", key: "invoice_no"}]
    },
    payment: {
      prefix: "new_payment", fields: [
        {role: "amount", label: "支付金额", type: "number"},
        {role: "order_no", label: "平台单号", type: "text"},
        {role: "merchant_no", label: "商户单号", type: "text"}
      ],
      suggestions: [{role: "amount", key: "amount"}, {role: "order_no", key: "order_no"}, {role: "merchant_no", key: "merchant_no"}]
    },
    transfer: {
      prefix: "new_transfer", fields: [
        {role: "amount", label: "转账金额", type: "number"}
      ],
      suggestions: [{role: "amount", key: "amount"}]
    },
    personal_transfer: {
      prefix: "new_personal_transfer", fields: [
        {role: "amount", label: "转账金额", type: "number"}
      ],
      suggestions: [{role: "amount", key: "amount"}]
    },
    refund: {
      prefix: "new_refund", fields: [
        {role: "amount", label: "退款金额", type: "number"},
        {role: "order_no", label: "平台单号", type: "text"},
        {role: "merchant_no", label: "商户单号", type: "text"}
      ],
      suggestions: [{role: "amount", key: "amount"}, {role: "order_no", key: "order_no"}, {role: "merchant_no", key: "merchant_no"}]
    },
    order: {
      prefix: "new_order", fields: [
        {role: "amount", label: "订单金额（选填）", type: "number"},
        {role: "order_no", label: "订单号", type: "text"},
        {role: "merchant_no", label: "商户单号", type: "text"}
      ],
      suggestions: [{role: "amount", key: "amount"}, {role: "order_no", key: "order_no"},
                    {role: "merchant_no", key: "merchant_no"}]
    },
    support: {
      prefix: "new_support", fields: [
        {role: "amount", label: "流水金额（选填）", type: "number"}
      ],
      suggestions: [{role: "amount", key: "amount"}]
    },
    item: {
      prefix: "new_item", fields: [
        {role: "items_summary", label: "内容摘要", type: "text"}
      ],
      suggestions: [{role: "items_summary", key: "items_summary"}]
    }
  };
  var draftCheckUrl = BOARD.urls.itemDraftCheck;
  var manualMatch = false;
  var draftWarnings = [];
  var lastDraftPayload = null;
  var draftTimer = null;

  function initPanel(focusAdvice) {
    var closeButton = PANEL.querySelector(".panel-close");
    if (closeButton) closeButton.addEventListener("click", closePanel);
    var adviceBox = PANEL.querySelector("#panel-advice");
    if (adviceBox) {
      var adviceButton = adviceBox.querySelector("#panel-advice-button");
      var adviceText = adviceBox.querySelector("#panel-advice-text");
      var requestAdvice = function () {
        if (adviceButton.disabled) return;
        adviceButton.disabled = true;
        adviceButton.textContent = "生成中…";
        adviceText.hidden = false;
        adviceText.textContent = "正在生成建议…";
        var token = adviceBox.querySelector("[name=csrfmiddlewaretoken]").value;
        fetch(adviceBox.dataset.url, {
          method: "POST",
          credentials: "same-origin",
          headers: {"X-CSRFToken": token, "X-Requested-With": "fetch"},
        })
          .then(function (resp) {
            return resp.json().then(function (data) { return {ok: resp.ok, data: data}; });
          })
          .then(function (result) {
            if (!result.ok) {
              adviceText.textContent = result.data.error || "生成建议失败，请稍后重试";
              adviceButton.disabled = false;
              adviceButton.textContent = "重试";
              return;
            }
            adviceText.textContent = result.data.advice;
            adviceButton.hidden = true;
          })
          .catch(function () {
            adviceText.textContent = "网络错误，请稍后重试";
            adviceButton.disabled = false;
            adviceButton.textContent = "重试";
          });
      };
      adviceButton.addEventListener("click", requestAdvice);
      if (focusAdvice) requestAdvice();
    }
    PANEL.querySelectorAll(".attach-preview").forEach(bindPreviewZoom);
    // 已保存附件可改类型：按类型显隐金额、单号与内容摘要输入
    PANEL.querySelectorAll(".attach-row-form").forEach(function (form) {
      var kindSelect = form.querySelector('[data-role="kind"]');
      if (!kindSelect) return;
      var syncFields = function () {
        form.querySelectorAll("[data-attach-field]").forEach(function (field) {
          field.hidden = field.dataset.attachField.split(",").indexOf(kindSelect.value) === -1;
        });
        var orderNoLabel = form.querySelector('[data-role="order-no-label"]');
        if (orderNoLabel) {
          orderNoLabel.textContent = kindSelect.value === "order" ? "订单号" : "平台单号";
        }
      };
      kindSelect.addEventListener("change", syncFields);
      if (form.closest(".adjustment-card")) {
        // 已保存调整的类型改了但尚未保存时，草稿核对也要按新类型重算净额
        kindSelect.addEventListener("change", function () {
          lastDraftPayload = null;
          scheduleCheck();
        });
      }
      syncFields();
    });
    PANEL.querySelectorAll("form[action]").forEach(function (form) {
      form.addEventListener("submit", function (e) {
        e.preventDefault();
        var isDelete = form.classList.contains("attach-delete-form");
        var proceed = isDelete
          ? confirmDialog({
              title: "删除附件",
              message: "删除这个附件？删除后无法恢复，仅可在操作留痕中追溯。",
              confirmLabel: "删除",
              danger: true
            })
          : Promise.resolve(true);
        proceed.then(function (confirmed) {
          if (!confirmed) return;
          var formData = new FormData(form);
          if (e.submitter && e.submitter.name) formData.append(e.submitter.name, e.submitter.value);
          fetch(form.getAttribute("action"), {
            method: "POST",
            body: formData,
            credentials: "same-origin",
            headers: {"X-Requested-With": "fetch"}
          })
            .then(function (resp) { return resp.json().then(function (data) { return {ok: resp.ok, data: data}; }); })
            .then(function (result) {
              if (result.ok && result.data.ok) {
                closePanel();
                location.reload();
              } else {
                showError(result.data.error || "保存失败");
              }
            })
            .catch(function () { showError("网络错误"); });
        });
      });
    });

    var itemForm = PANEL.querySelector("#panel-form");
    if (!itemForm) return;
    var batchField = itemForm.querySelector('[name="batch"]');
    var groupField = itemForm.querySelector('[name="group"]');
    if (batchField && groupField) {
      // 换组后目标批次随组变化，重新打开面板取该组的缺省批次
      groupField.addEventListener("change", function () {
        openPanel(BOARD.urls.itemCreate + '?group=' + encodeURIComponent(groupField.value));
      });
    }
    manualMatch = false;
    draftWarnings = [];
    lastDraftPayload = null;
    var csrfInput = itemForm.querySelector("[name=csrfmiddlewaretoken]");
    var adjustmentRows = PANEL.querySelector("#panel-adjustment-rows");
    var adjustmentAdd = PANEL.querySelector("#panel-add-adjustment");
    function renumberAdjustments() {
      if (!adjustmentRows) return;
      Array.prototype.forEach.call(adjustmentRows.children, function (row, index) {
        Array.prototype.forEach.call(row.querySelectorAll("[data-role]"), function (el) {
          if (el.tagName === "BUTTON") return;
          el.name = "new_adjustment_" + index + "_" + el.dataset.role;
        });
      });
    }
    if (adjustmentAdd && adjustmentRows) {
      adjustmentAdd.addEventListener("click", function () {
        var template = PANEL.querySelector("#panel-adjustment-template");
        var row = template.content.firstElementChild.cloneNode(true);
        row.querySelector('[data-role="remove"]').addEventListener("click", function () {
          row.remove();
          renumberAdjustments();
          lastDraftPayload = null;
          scheduleCheck();
        });
        adjustmentRows.appendChild(row);
        renumberAdjustments();
        row.querySelectorAll("input, select").forEach(function (input) {
          input.addEventListener("input", function () {
            lastDraftPayload = null;
            scheduleCheck();
          });
        });
        var amountInput = row.querySelector('[data-role="amount"]');
        if (amountInput) amountInput.focus();
      });
    }
    var prefillUrl = BOARD.urls.itemPrefill;
    var suggestUrl = BOARD.urls.itemSuggest;
    var actualInput = document.getElementById("id_actual_amount");
    var invoiceInput = document.getElementById("id_invoice_amount");
    var actualEdited = document.getElementById("id_actual_amount_edited");
    var invoiceEdited = document.getElementById("id_invoice_amount_edited");
    var totalsStale = {actual: false, invoice: false};
    var titleInput = itemForm.querySelector("#id_title");
    var categoryInput = itemForm.querySelector("#id_category");
    var itemSuggestionBox = PANEL.querySelector("#panel-item-suggestion");
    var itemSuggestionTimer = null;
    var itemSuggestionRequest = 0;
    var reconcileBox = PANEL.querySelector("#panel-reconcile");
    var summaryBox = PANEL.querySelector("#panel-ai-summary");
    var hintBox = PANEL.querySelector("#panel-submit-hint");

    function markEdited(input, marker) {
      input.dataset.dirty = "1";
      if (marker) marker.value = "1";
    }
    function savedAmountDiffers(input, expected) {
      var raw = input.value.trim();
      if (raw === "") return false;
      var parsed = parseFloat(raw);
      return isNaN(parsed) || Math.abs(parsed - expected) > 0.005;
    }
    var initialTotals = compute();
    if (actualInput && savedAmountDiffers(actualInput, initialTotals.net)) {
      markEdited(actualInput, actualEdited);
    }
    if (invoiceInput && savedAmountDiffers(invoiceInput, initialTotals.invoiceTotal)) {
      markEdited(invoiceInput, invoiceEdited);
    }
    if (actualInput) {
      actualInput.addEventListener("input", function () {
        markEdited(actualInput, actualEdited);
        render();
        scheduleCheck();
      });
    }
    if (invoiceInput) {
      invoiceInput.addEventListener("input", function () {
        markEdited(invoiceInput, invoiceEdited);
        render();
        scheduleCheck();
      });
    }

    function invalidateTotal(kind) {
      if (kind === "payment" || kind === "transfer" || kind === "personal_transfer" || kind === "refund") {
        totalsStale.actual = true;
      }
      if (kind === "invoice") totalsStale.invoice = true;
    }

    function cards(kind) {
      var selector = kind ? '.attach-card[data-kind="' + kind + '"]' : ".attach-card";
      return Array.prototype.slice.call(PANEL.querySelectorAll(selector));
    }
    function value(card, role) {
      var input = card.querySelector('[data-role="' + role + '"]');
      return input ? input.value.trim() : "";
    }
    function number(card, role) {
      var raw = value(card, role);
      if (!raw) return 0;
      var parsed = parseFloat(raw);
      return isNaN(parsed) ? 0 : parsed;
    }
    function total(list) {
      return list.reduce(function (sum, card) { return sum + number(card, "amount"); }, 0);
    }
    function round2(n) { return Math.round(n * 100) / 100; }

    function addStep(card, text) {
      var line = document.createElement("div");
      line.textContent = "· " + text;
      card.querySelector(".timeline").appendChild(line);
    }
    function setStatus(card, text, state) {
      var el = card.querySelector(".attach-status");
      el.textContent = text;
      el.className = "attach-status" + (state ? " " + state : "");
    }
    function setOcr(card, result) {
      var ocr = card.querySelector('[data-role="ocr"]');
      if (ocr) ocr.value = JSON.stringify(result);
      if (result.remark_order_no) card.dataset.remark = result.remark_order_no;
    }

    function cardContainer(kind) { return PANEL.querySelector("#panel-cards-" + kind); }
    function uploadInput(kind) { return PANEL.querySelector("#panel-upload-" + kind); }

    function renumberCard(card, index) {
      var prefix = KINDS[card.dataset.kind].prefix;
      Array.prototype.forEach.call(card.querySelectorAll("[data-role]"), function (el) {
        el.name = prefix + "_" + index + "_" + el.dataset.role;
      });
    }
    function freshCards(kind) {
      return cards(kind).filter(function (card) { return !!card._file; });
    }
    function syncFiles(kind) {
      var input = uploadInput(kind);
      if (!input) return;
      var transfer = new DataTransfer();
      freshCards(kind).forEach(function (card, index) {
        transfer.items.add(card._file);
        renumberCard(card, index);
      });
      input.files = transfer.files;
    }

    function confirmField(card, role) {
      var input = card.querySelector('[data-role="' + role + '"]');
      var suggest = card.querySelector('.suggest[data-role="' + role + '"]');
      if (input && input.value.trim() && suggest) suggest.remove();
    }

    function suggest(card, role, raw, label) {
      if (raw === null || raw === undefined) return;
      var text = typeof raw === "number" ? raw.toFixed(2) : String(raw).trim();
      if (!text || text === "0.00") return;
      var input = card.querySelector('[data-role="' + role + '"]');
      if (!input || input.value.trim()) return;
      var box = card.querySelector(".attach-suggestions");
      if (box.querySelector('[data-role="' + role + '"]')) return;
      var line = document.createElement("div");
      line.className = "suggest";
      line.dataset.role = role;
      var caption = document.createElement("span");
      caption.textContent = "AI 建议 " + (label ? label + "：" : "") + text;
      var use = document.createElement("button");
      use.type = "button";
      use.textContent = "采用";
      use.addEventListener("click", function () {
        input.value = text;
        line.remove();
        if (role === "amount") invalidateTotal(card.dataset.kind);
        render();
      });
      line.appendChild(caption);
      line.appendChild(use);
      box.appendChild(line);
    }

    function clearItemSuggestion() {
      if (!itemSuggestionBox) return;
      itemSuggestionBox.hidden = true;
      itemSuggestionBox.textContent = "";
    }

    var SUGGEST_KINDS = ["invoice", "payment", "transfer", "personal_transfer", "support"];
    function suggestionRecords() {
      var records = [];
      SUGGEST_KINDS.forEach(function (kind) {
        freshCards(kind).forEach(function (card) {
          var ocrInput = card.querySelector('[data-role="ocr"]');
          if (!ocrInput || !ocrInput.value) return;
          var ocr;
          try {
            ocr = JSON.parse(ocrInput.value);
          } catch (e) {
            return;
          }
          records.push({
            kind: kind,
            amount: kind === "invoice" ? ocr && ocr.invoice_amount : ocr && ocr.amount,
            items_summary: (ocr && ocr.items_summary) || "",
            invoice_date: (ocr && ocr.invoice_date) || "",
            travel_date: (ocr && ocr.travel_date) || "",
            paid_on: (ocr && ocr.paid_on) || "",
            departure: (ocr && ocr.departure) || "",
            destination: (ocr && ocr.destination) || ""
          });
        });
      });
      return records.filter(function (record) {
        return record.items_summary || record.invoice_date || record.travel_date
          || record.paid_on || record.departure || record.destination;
      });
    }

    function scheduleItemSuggestion() {
      if (!itemSuggestionBox) return;
      if (titleInput && titleInput.value.trim() && categoryInput && categoryInput.value) {
        clearItemSuggestion();
        return;
      }
      clearTimeout(itemSuggestionTimer);
      itemSuggestionTimer = setTimeout(refreshItemSuggestion, 400);
    }

    function refreshItemSuggestion() {
      var records = suggestionRecords();
      if (!records.length) {
        itemSuggestionRequest += 1;
        clearItemSuggestion();
        return;
      }
      var request = ++itemSuggestionRequest;
      fetch(suggestUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: {"Content-Type": "application/json", "X-CSRFToken": csrfInput.value},
        body: JSON.stringify({records: records})
      })
        .then(function (resp) { return resp.ok ? resp.json() : {}; })
        .then(function (data) {
          if (request !== itemSuggestionRequest) return;
          renderItemSuggestion((data && data.suggestion) || null);
        })
        .catch(function () {
          if (request === itemSuggestionRequest) clearItemSuggestion();
        });
    }

    function renderItemSuggestion(suggestion) {
      if (!itemSuggestionBox) return;
      if (!suggestion || !suggestion.title) {
        clearItemSuggestion();
        return;
      }
      var categoryOption = suggestion.category_id && categoryInput
        ? categoryInput.querySelector('option[value="' + suggestion.category_id + '"]')
        : null;
      var caption = document.createElement("span");
      caption.textContent = "AI 建议 明细：" + suggestion.title
        + (categoryOption ? " 类别：" + categoryOption.textContent : "");
      var use = document.createElement("button");
      use.type = "button";
      use.textContent = "采用";
      use.addEventListener("click", function () {
        if (titleInput && !titleInput.value.trim()) {
          titleInput.value = suggestion.title;
          titleInput.dispatchEvent(new Event("input", {bubbles: true}));
        }
        if (categoryInput && categoryOption && !categoryInput.value) {
          categoryInput.value = String(suggestion.category_id);
          categoryInput.dispatchEvent(new Event("change", {bubbles: true}));
        }
        clearItemSuggestion();
      });
      var ignore = document.createElement("button");
      ignore.type = "button";
      ignore.className = "secondary";
      ignore.textContent = "忽略";
      ignore.addEventListener("click", clearItemSuggestion);
      itemSuggestionBox.textContent = "";
      itemSuggestionBox.appendChild(caption);
      itemSuggestionBox.appendChild(use);
      itemSuggestionBox.appendChild(ignore);
      itemSuggestionBox.hidden = false;
    }

    function addCard(kind, file) {
      var card = document.getElementById("card-template").content.firstElementChild.cloneNode(true);
      card.dataset.kind = kind;
      card._file = file;
      card.querySelector(".attach-name").textContent = file.name;
      var preview = card.querySelector(".attach-preview");
      var url = URL.createObjectURL(file);
      card._url = url;
      if (/\.pdf$/i.test(file.name)) {
        if (WECHAT_ANDROID) {
          preview.appendChild(pdfNote());
        } else {
          var frame = document.createElement("iframe");
          frame.src = url;
          preview.appendChild(frame);
        }
      } else {
        var img = document.createElement("img");
        img.src = url;
        preview.appendChild(img);
      }
      bindPreviewZoom(preview);
      var fields = card.querySelector(".attach-fields");
      KINDS[kind].fields.forEach(function (field) {
        var label = document.createElement("label");
        label.className = "attach-field";
        label.textContent = field.label;
        var input = document.createElement("input");
        input.type = field.type;
        if (field.type === "number") input.step = "0.01";
        input.dataset.role = field.role;
        input.addEventListener("input", function () {
          confirmField(card, field.role);
          if (field.role === "amount") invalidateTotal(kind);
          render();
          scheduleCheck();
        });
        label.appendChild(input);
        fields.appendChild(label);
      });
      var ocr = document.createElement("input");
      ocr.type = "hidden";
      ocr.dataset.role = "ocr";
      fields.appendChild(ocr);
      card.querySelector(".attach-remove").addEventListener("click", function () {
        var hadAmount = value(card, "amount") !== "";
        if (card._url) URL.revokeObjectURL(card._url);
        card.remove();
        if (hadAmount) invalidateTotal(kind);
        syncFiles(kind);
        render();
        if (SUGGEST_KINDS.indexOf(kind) !== -1) scheduleItemSuggestion();
      });
      setStatus(card, "识别中…");
      addStep(card, "已选择文件 " + file.name);
      cardContainer(kind).appendChild(card);
      return card;
    }

    function recognize(card, file, kind) {
      var data = new FormData();
      data.append("file", file);
      data.append("kind", kind);
      fetch(prefillUrl, {
        method: "POST",
        body: data,
        credentials: "same-origin",
        headers: {"X-CSRFToken": csrfInput.value}
      })
        .then(function (resp) { return resp.ok ? resp.json() : {}; })
        .then(function (result) { applyResult(card, kind, result || {}); })
        .catch(function () {
          setStatus(card, "未识别，请手动填写", "warn");
          addStep(card, "识别请求失败");
          render();
        });
    }

    function applyResult(card, kind, result) {
      setOcr(card, result);
      if (SUGGEST_KINDS.indexOf(kind) !== -1) scheduleItemSuggestion();
      if (result && !result._source && result.needs_review) {
        // PDF 打不开或超限：识别服务带可操作提示的未识别结果，直接展示提示
        setStatus(card, "未识别，请按提示处理", "warn");
        addStep(card, result.review_reason || "未能识别");
        render();
        return;
      }
      if (!result || !result._source) {
        setStatus(card, "未识别，请手动填写", "warn");
        addStep(card, "未识别到可回填字段");
        render();
        return;
      }
      var isPdf = /\.pdf$/i.test(card._file.name);
      var fromText = isPdf && result._source === "text";
      setStatus(card, "已识别（来源：" + (fromText ? "文本" : "图像") + "）", "ok");
      if (fromText) {
        addStep(card, "PDF 提文本成功");
      } else if (isPdf) {
        addStep(card, "PDF 无文本，已转图像识别");
      } else {
        addStep(card, "图像识别");
      }
      var filled = 0;
      KINDS[kind].suggestions.forEach(function (item) {
        var raw = result[item.key];
        var text = raw === null || raw === undefined ? "" : String(raw).trim();
        if (!text) return;
        filled++;
        suggest(card, item.role, text);
      });
      addStep(card, "识别完成，回填建议 " + filled + " 项");
      if (result.review_reason) addStep(card, result.review_reason);  // 单号被纠正等需核对的识别原因
      render();
    }

    PANEL.querySelectorAll("input[type=file][data-kind]").forEach(function (input) {
      input.addEventListener("change", function () {
        var kind = input.dataset.kind;
        Array.prototype.forEach.call(input.files, function (file) {
          var card = addCard(kind, file);
          recognize(card, file, kind);
        });
        syncFiles(kind);
        render();
      });
    });

    function compute() {
      var invoiceCards = cards("invoice");
      var paymentCards = cards("payment");
      var transferCards = cards("transfer");
      var personalTransferCards = cards("personal_transfer");
      var paymentSideCards = paymentCards.concat(transferCards, personalTransferCards);
      var refundCards = cards("refund");
      var invoiceTotal = round2(total(invoiceCards));
      var paymentTotal = round2(total(paymentSideCards));
      var refundTotal = round2(total(refundCards));
      var net = round2(paymentTotal - refundTotal);

      var payable = [];
      paymentCards.forEach(function (card) {
        [value(card, "order_no"), value(card, "merchant_no")].forEach(function (key) {
          if (key) payable.push(key);
        });
      });
      var matched = false;
      var remarks = 0;
      invoiceCards.forEach(function (card) {
        var remark = (card.dataset.remark || "").trim();
        if (!remark) return;
        remarks++;
        if (payable.indexOf(remark) >= 0) matched = true;
      });

      return {
        invoiceCards: invoiceCards, paymentCards: paymentCards, transferCards: transferCards,
        personalTransferCards: personalTransferCards,
        paymentSideCards: paymentSideCards, refundCards: refundCards,
        invoiceTotal: invoiceTotal, paymentTotal: paymentTotal, refundTotal: refundTotal,
        net: net, matched: matched, remarks: remarks
      };
    }

    // 警告规则本体在 core/validation.py，这里只把草稿送服务端核对后展示结果
    function checkDraft() {
      var drafts = cards()
        .filter(function (card) {
          return card.dataset.kind !== "discount" && card.dataset.kind !== "deduction";
        })
        .map(function (card) {
          return {
            kind: card.dataset.kind,
            amount: value(card, "amount"),
            order_no: value(card, "order_no"),
            ocr: card.querySelector('[data-role="ocr"]') ? card.querySelector('[data-role="ocr"]').value : ""
          };
        });
      var adjustments = [];
      PANEL.querySelectorAll(".adjustment-card").forEach(function (card) {
        var amount = card.querySelector('input[name="amount"]');
        var note = card.querySelector('input[name="note"]');
        var kindSelect = card.querySelector('select[name="kind"]');
        adjustments.push({
          kind: kindSelect ? kindSelect.value : card.dataset.kind,
          amount: amount ? amount.value : "",
          note: note ? note.value : ""
        });
      });
      if (adjustmentRows) {
        Array.prototype.forEach.call(adjustmentRows.children, function (row) {
          adjustments.push({
            kind: row.querySelector('[data-role="kind"]').value,
            amount: row.querySelector('[data-role="amount"]').value,
            note: row.querySelector('[data-role="note"]').value
          });
        });
      }
      var payload = JSON.stringify({
        actual_amount: actualInput ? actualInput.value : "",
        invoice_amount: invoiceInput ? invoiceInput.value : "",
        attachments: drafts,
        adjustments: adjustments
      });
      if (payload === lastDraftPayload) return;  // 内容未变不重查，隔断“核对触发渲染、渲染又触发核对”的循环
      lastDraftPayload = payload;
      fetch(draftCheckUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: {"X-CSRFToken": csrfInput.value, "Content-Type": "application/json"},
        body: payload
      })
        .then(function (resp) { return resp.ok ? resp.json() : null; })
        .then(function (data) {
          if (!data) return;
          draftWarnings = data.warnings || [];
          render();
        })
        .catch(function () {});
    }
    function scheduleCheck() {
      clearTimeout(draftTimer);
      draftTimer = setTimeout(checkDraft, 400);
    }

    function autofillTotals(state) {
      if (actualInput && !actualInput.dataset.dirty && totalsStale.actual
          && state.net >= 0) {
        actualInput.value = state.net.toFixed(2);
      }
      if (invoiceInput && !invoiceInput.dataset.dirty && totalsStale.invoice) {
        invoiceInput.value = state.invoiceTotal.toFixed(2);
      }
    }

    function refreshSummary(state) {
      var fresh = freshCards();
      var savedCount = cards().filter(function (card) {
        return card.dataset.kind !== "discount" && card.dataset.kind !== "deduction";
      }).length - fresh.length;
      var recognized = fresh.filter(function (card) {
        return card.querySelector(".attach-status.ok");
      }).length;
      var pending = PANEL.querySelectorAll(".attach-suggestions .suggest").length;
      var unfilled = fresh.filter(function (card) {
        return (card.dataset.kind !== "order" && card.dataset.kind !== "item"
                && value(card, "amount") === "");
      }).length;
      var passed = pending === 0 && unfilled === 0 && draftWarnings.length === 0
        && (state.matched || manualMatch || state.paymentSideCards.length === 0 || state.remarks === 0);

      var text;
      if (!fresh.length && !savedCount) {
        text = "尚未上传附件";
      } else if (!fresh.length) {
        text = "已保存 " + savedCount + " 张附件";
      } else {
        text = (savedCount ? "已保存 " + savedCount + " 张附件 · " : "")
          + "已识别 " + recognized + "/" + fresh.length + " 张 · 待确认建议 " + pending + " 条";
        if (unfilled) text += " · 未填金额 " + unfilled + " 张";
        if (draftWarnings.length) text += " · 服务端核对有 " + draftWarnings.length + " 条警告";
        else if (state.matched) text += " · 单号已互配";
        else if (state.remarks) text += " · 单号未互配";
        text += passed ? " · AI 已核对完毕" : " · 待人工核对";
      }
      summaryBox.textContent = text;
      summaryBox.className = "ai-summary" + (fresh.length === 0 ? "" : (passed ? " ok" : " warn"));

      if (fresh.length && !passed) {
        hintBox.hidden = false;
        hintBox.textContent = "有事项待核对（不阻断提交）";
      } else {
        hintBox.hidden = true;
      }
    }

    function render() {
      if (!PANEL.querySelector("#panel-reconcile")) return;
      var state = compute();
      autofillTotals(state);
      state = compute();  // 回填后重算，避免拿陈旧输入值判不一致
      reconcileBox.textContent = "";
      function addLine(className, segments) {
        var div = document.createElement("div");
        div.className = className;
        segments.forEach(function (seg) {
          if (seg.bold) {
            var bold = document.createElement("b");
            bold.textContent = seg.text;
            div.appendChild(bold);
          } else {
            div.appendChild(document.createTextNode(seg.text));
          }
        });
        reconcileBox.appendChild(div);
      }
      addLine("line", [
        { text: "发票 " }, { text: String(state.invoiceCards.length), bold: true },
        { text: " 张，合计 " }, { text: "¥" + state.invoiceTotal.toFixed(2), bold: true },
        { text: "。付款凭证 " }, { text: String(state.paymentSideCards.length), bold: true },
        { text: " 笔，合计 " }, { text: "¥" + state.paymentTotal.toFixed(2), bold: true },
        { text: "。退款 " }, { text: "¥" + state.refundTotal.toFixed(2), bold: true },
        { text: "。净额 " }, { text: "¥" + state.net.toFixed(2), bold: true },
      ]);
      if (state.matched) {
        addLine("line ok", [{ text: "单号已互配" }]);
      } else if (state.remarks) {
        addLine("line muted", [{ text: "未见互配单号（可能截图无单号，请人工确认）" }]);
      } else {
        addLine("line muted", [{ text: "无发票备注单号可比对" }]);
      }
      draftWarnings.forEach(function (warning) {
        addLine("line warn", [{ text: warning }]);
      });
      scheduleCheck();
      if (state.remarks && !state.matched) {
        var label = document.createElement("label");
        label.className = "line";
        var checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.id = "panel-manual-match";
        checkbox.checked = manualMatch;
        label.appendChild(checkbox);
        label.appendChild(document.createTextNode(" 我已人工核对单号"));
        reconcileBox.appendChild(label);
      }
      var box = PANEL.querySelector("#panel-manual-match");
      if (box) {
        box.addEventListener("change", function () {
          manualMatch = box.checked;
          render();
        });
      }
      refreshSummary(state);
    }

    render();
  }
})();
})();
