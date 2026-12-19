'use strict';

(() => {
  const dialog = $('liquidation-dialog');
  const input = $('liquidation-input');
  const templateCard = $('liquidation-template');
  const thumbnail = $('liquidation-thumbnail');
  const mode = () => $('liquidation-mode').querySelector(':checked').value;
  const parentReminder = '整款清算时，请同时填入父 ASIN 和所有需要换图的子 ASIN。';
  let phase = 'setup';
  let working = false;
  let template;
  let outputRoot;
  let plan;
  let excluded = [];
  let reviewedValues;
  let nativeReply;

  const slotBoxes = Array.from({length:9}, (_, index) => {
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.value = M.slot(index + 1);
    const label = document.createElement('label');
    label.title = box.value;
    label.append(box, slotName(box.value));
    $('liquidation-slots').append(label);
    return box;
  });

  function slotName(value) {
    return value === 'MAIN' ? '主图' : '附图' + Number(value.slice(2));
  }

  function slotSummary(slots) {
    if (slots.length === slotBoxes.length) return '全部 9 个位置（主图及附图1至8）';
    return slots.map(value => slotName(value) + '（' + value + '）').join('、');
  }

  function selectedSlots() {
    return slotBoxes.filter(box => box.checked).map(box => box.value);
  }

  function selectSlots(preset) {
    for (const box of slotBoxes) {
      box.checked = preset === 'all' || preset === (box.value === 'MAIN' ? 'main' : 'aux');
    }
    updateControls();
  }

  for (const preset of ['all', 'main', 'aux', 'none']) {
    $('liquidation-slots-' + preset).onclick = () => selectSlots(preset);
  }
  $('liquidation-slots').onchange = updateControls;

  function showError(message = '') {
    const box = $('liquidation-error');
    box.textContent = message;
    box.hidden = !message;
  }

  function updateControls() {
    const setup = phase === 'setup';
    const review = phase === 'review';
    const result = phase === 'result';
    $('liquidation-title').textContent = result ? '清算图包已生成' : review ? '确认清算图包' : '清算图包';
    templateCard.hidden = result;
    $('liquidation-template-actions').hidden = $('liquidation-drop-tip').hidden = !setup;
    $('liquidation-setup').hidden = !setup;
    $('liquidation-review').hidden = !review;
    $('liquidation-result').hidden = !result;
    $('liquidation-preview').hidden = !setup;
    $('liquidation-back').hidden = $('liquidation-run').hidden = !review;
    $('liquidation-open').hidden = !result;
    $('liquidation-remaining').hidden = !result || !excluded.length;
    for (const button of $('liquidation-problems').querySelectorAll('button')) button.disabled = working;
    $('liquidation-remaining').disabled = working;
    for (const id of ['close', 'back', 'open', 'select-template', 'choose-output', 'mode', 'input', 'slot-field']) {
      $('liquidation-' + id).disabled = working;
    }
    const count = selectedSlots().length;
    $('liquidation-slot-count').textContent = `已选 ${count}/${slotBoxes.length}` + (count ? '' : '，请至少选择一个位置');
    $('liquidation-default-template').disabled = working || template?.is_default === true;
    $('liquidation-preview').disabled = working || !template || !input.value.trim() || !count;
    $('liquidation-run').disabled = working || !plan?.preview_id;
  }

  function updateInputHint() {
    const product = mode() === 'product';
    $('liquidation-input-label').textContent = product ? '款号' : 'ASIN';
    input.placeholder = product ? '例如 A1001，每行一个款号' : '例如 B0EXAMPLE1，每行一个 ASIN';
    $('liquidation-input-tip').textContent = product
      ? '按当前报告查找父体和有效子体。有待核对的款号会单独列出。'
      : parentReminder + '可直接粘贴表格，也支持空格和中英文逗号。';
  }

  function showTemplate(selected) {
    template = selected;
    $('liquidation-template-name').textContent = selected
      ? (selected.is_default ? '默认纯白图' : selected.name)
      : '尚未选定清算图片';
    $('liquidation-template-details').textContent = selected
      ? `${selected.width} × ${selected.height} · ${selected.format}`
      : '';
    if (selected?.thumbnail_url) thumbnail.src = selected.thumbnail_url;
    else thumbnail.removeAttribute('src');
    thumbnail.hidden = !selected?.thumbnail_url;
  }

  function showOutput(path) {
    outputRoot = path || '';
    $('liquidation-output-root').textContent = outputRoot || '尚未选择输出目录';
    $('liquidation-choose-output').textContent = outputRoot ? '更改' : '选择目录';
  }

  async function operate(message, action) {
    if (working) return;
    working = true;
    showError();
    const status = $('liquidation-status');
    status.textContent = message;
    status.hidden = false;
    updateControls();
    try {
      await action();
    } catch (error) {
      showError(error.message);
    } finally {
      status.hidden = true;
      working = false;
      updateControls();
    }
  }

  async function loadTemplate(path) {
    showTemplate(null);
    showTemplate(await api('/api/liquidation/template', {template:path}));
  }

  function showProblems({mode, problems, groups}) {
    const incomplete = mode === 'product';
    const possibleProducts = problems.some(issue => issue.looks_like_product);
    const canUseCodes = possibleProducts && problems.every(issue =>
      issue.looks_like_product && /^[A-Za-z0-9]{10}$/.test(issue.input));
    const completeOnly = incomplete && groups.length > 0;
    $('liquidation-problem-title').textContent = incomplete
      ? `${problems.length} 款未齐，请核对`
      : possibleProducts ? '输入中有商品报告里的款号，请核对输入方式' : '请修正以下输入后重新预览';
    const issueList = $('liquidation-problem-list');
    issueList.replaceChildren();
    for (const problem of problems) {
      const row = document.createElement('li');
      row.textContent = [problem.input, problem.message].filter(Boolean).join(' — ');
      if (incomplete && problem.product && !problem.manual_asins_required && window.reviewLiquidationProduct) {
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = '处理此款';
        button.onclick = () => operate('正在核对该款 ASIN…', async () => {
          if (await window.reviewLiquidationProduct(problem.product)) {
            await loadReview(reviewedValues, excluded);
          }
        });
        row.append(' ', button);
      }
      issueList.append(row);
    }
    $('liquidation-problems').hidden = !problems.length;
    $('liquidation-decisions').hidden = !completeOnly && !possibleProducts;
    $('liquidation-complete-only').hidden = !completeOnly;
    $('liquidation-complete-only').textContent = `仅预览已齐的 ${groups.length} 款`;
    $('liquidation-as-products').hidden = !possibleProducts;
    $('liquidation-as-asins').hidden = !canUseCodes;
  }

  function exclusionNote() {
    return excluded.length ? `\n本批跳过 ${excluded.length} 个未齐款号（${excluded.join('、')}）。` : '';
  }

  function displayReview(next) {
    plan = next;
    if (next.template?.thumbnail_url) showTemplate(next.template);
    const count = next.asin_count;
    const parentCount = new Set(next.groups.map(group => group.parent_asin).filter(Boolean)).size;
    const roles = parentCount ? `（${parentCount} 个父 ASIN，${count - parentCount} 个子 ASIN）` : '';
    const duplicate = next.duplicate_count ? `，输入去重 ${next.duplicate_count} 项` : '';
    const end = count > 0 ? `，${next.image_count} 张图片（${next.zip_count} 个 ZIP）` : '';
    const matched = next.mode === 'product' && next.problems.length ? '已齐款号共' : '识别到';
    $('liquidation-review-hint').textContent = '本批所选位置均使用上方图片。' +
      (next.mode === 'asin' ? parentReminder : '');
    $('liquidation-review-summary').textContent = `${matched} ${count} 个 ASIN${roles}${end}${duplicate}。` +
      '\n生成位置　' + slotSummary(next.slots) + exclusionNote();
    $('liquidation-review-output').textContent = '输出目录 ' + next.output_root;
    showProblems(next);
    const groups = $('liquidation-groups');
    groups.replaceChildren();
    for (const {product, asins, parent_asin: parentAsin, manual_mapping_required: manual} of next.groups) {
      const group = document.createElement('details');
      group.className = 'review-group';
      const summary = document.createElement('summary');
      const listedAsins = asins.filter(asin => asin !== parentAsin);
      summary.textContent = parentAsin
        ? `${product} · 父 ASIN ${parentAsin} · ${listedAsins.length} 个子 ASIN`
        : `${product || '指定 ASIN'} · ${listedAsins.length} 个 ASIN`;
      if (manual) {
        summary.textContent += ' · 颜色有歧义，请核对整款 ASIN';
        group.open = true;
      }
      const members = document.createElement('ul');
      members.className = 'liquidation-asins';
      for (const asin of listedAsins) {
        const row = document.createElement('li');
        row.textContent = asin;
        members.append(row);
      }
      group.append(summary, members);
      groups.append(group);
    }
    phase = 'review';
    dialog.scrollTop = 0;
  }

  function displayResult(result) {
    $('liquidation-result-summary').textContent =
      `已为 ${result.asin_count} 个 ASIN 生成 ${result.image_count} 张图片，共 ${result.zip_count} 个 ZIP。` +
      '\n生成位置　' + slotSummary(plan.slots) + exclusionNote();
    $('liquidation-result-path').textContent = result.output_dir;
    const archives = $('liquidation-archives');
    archives.replaceChildren();
    for (const archive of result.archives) {
      const row = document.createElement('li');
      row.textContent = `${fileName(archive.path)} · ${archive.count} 张图片`;
      archives.append(row);
    }
    phase = 'result';
    dialog.scrollTop = 0;
  }

  $('liquidation-button').onclick = async () => {
    if (!mayReceiveDrop() || working) return;
    phase = 'setup';
    plan = null;
    excluded = [];
    input.value = '';
    $('liquidation-mode').querySelector('[value="asin"]').checked = true;
    showTemplate(null);
    showOutput(S.output_root);
    updateInputHint();
    selectSlots('all');
    dialog.showModal();
    await operate('正在读取默认纯白图和输出设置…', async () => {
      const [picture, settings] = await Promise.allSettled([loadTemplate(), api('/api/settings')]);
      const errors = [];
      if (picture.status === 'rejected') errors.push(picture.reason.message);
      if (settings.status === 'fulfilled') showOutput(settings.value.output_root);
      else errors.push(settings.reason.message);
      if (errors.length) throw Error(errors.join('\n'));
    });
    input.focus();
  };

  $('liquidation-mode').onchange = updateInputHint;
  input.oninput = () => { showError(); updateControls(); };
  $('liquidation-close').onclick = () => dialog.close();
  function returnToSetup() {
    if (working) return;
    phase = 'setup';
    plan = null;
    excluded = [];
    showError();
    updateControls();
    input.focus();
  }
  $('liquidation-back').onclick = returnToSetup;
  $('liquidation-remaining').onclick = () => {
    input.value = excluded.join('\n');
    returnToSetup();
  };
  dialog.addEventListener('cancel', event => { if (working) event.preventDefault(); });
  thumbnail.onerror = () => { thumbnail.hidden = true; };

  $('liquidation-select-template').onclick = () => operate('请选择一张本机图片…', async () => {
    const chosen = await api('/api/liquidation/select', {});
    if (chosen.path) await loadTemplate(chosen.path);
  });
  $('liquidation-default-template').onclick = () => operate('正在读取默认纯白图…', () => loadTemplate());
  $('liquidation-choose-output').onclick = () => operate('请选择输出目录…', async () => {
    if (await chooseOutput()) showOutput(S.output_root);
  });
  async function loadReview(values, skipped, confirmAsins = false) {
    const slots = selectedSlots();
    if (!slots.length) throw Error('请至少选择一个清算位置。');
    const next = await api('/api/liquidation/preview', {
      mode:mode(), values, slots, output_root:outputRoot, confirm_asins:confirmAsins,
      template:template.is_default ? undefined : template.path,
    });
    if (!Array.isArray(next.slots) || next.slots.length !== slots.length ||
        next.slots.some((value, i) => value !== slots[i])) {
      throw Error('后台返回的位置与选择不一致，请重启图序后重新预览。');
    }
    reviewedValues = values;
    excluded = skipped;
    displayReview(next);
  }

  $('liquidation-complete-only').onclick = () => operate('正在核对已齐款号…', () =>
    loadReview(plan.groups.map(group => group.product).join('\n'),
      [...excluded, ...plan.problems.map(issue => issue.input)]));
  $('liquidation-as-products').onclick = () => {
    $('liquidation-mode').querySelector('[value="product"]').checked = true;
    updateInputHint();
    returnToSetup();
    return previewInput();
  };
  $('liquidation-as-asins').onclick = () => operate('正在核对指定 ASIN…', () =>
    loadReview(reviewedValues, [], true));
  async function previewInput() {
    await operate('正在核对图片、ASIN 和 ZIP 数量…', async () => {
      if (!outputRoot) {
        if (!await chooseOutput()) return;
        showOutput(S.output_root);
      }
      await loadReview(input.value, []);
    });
    if (phase === 'review') {
      $(plan.preview_id ? 'liquidation-run' : 'liquidation-back').focus();
    }
  }
  $('liquidation-preview').onclick = previewInput;
  $('liquidation-run').onclick = async () => {
    await operate('正在生成并校验清算 ZIP…', async () => {
      displayResult(await api('/api/liquidation/run', {preview_id:plan.preview_id}));
    });
    if (phase === 'result') $('liquidation-open').focus();
  };
  $('liquidation-open').onclick = () => operate('正在打开输出目录…', async () => {
    await api('/api/liquidation/open', {preview_id:plan.preview_id});
  });

  const desktopBridge = window.chrome?.webview;
  function overTemplate(event) {
    return dialog.open && phase === 'setup' && !working
      && templateCard.contains(event.target) && externalFiles(event);
  }
  function highlightDrop(active) {
    templateCard.classList.toggle('drop-active', active);
  }
  for (const kind of ['dragenter', 'dragover']) {
    window.addEventListener(kind, event => {
      const active = overTemplate(event);
      highlightDrop(active);
      if (!active) return;
      event.preventDefault();
      event.stopPropagation();
      event.dataTransfer.dropEffect = 'copy';
    }, true);
  }
  window.addEventListener('dragleave', event => {
    if (!templateCard.contains(event.relatedTarget)) highlightDrop(false);
  }, true);
  window.addEventListener('blur', () => highlightDrop(false));
  dialog.addEventListener('close', () => highlightDrop(false));

  function desktopTemplatePaths(files) {
    if (!desktopBridge?.postMessageWithAdditionalObjects) throw Error('请点击“更换图片”选择本机图片。');
    const request = crypto.randomUUID().replaceAll('-', '');
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        nativeReply = null;
        reject(Error('未收到拖入图片的本机路径，请点击“更换图片”。'));
      }, 5000);
      function finish(error, paths) {
        clearTimeout(timer);
        nativeReply = null;
        if (error) reject(Error(error));
        else resolve(paths);
      }
      nativeReply = {request, finish};
      try {
        desktopBridge.postMessageWithAdditionalObjects({kind:'glassbox-liquidation-drop', request_id:request}, files);
      } catch (error) {
        finish(error.message);
      }
    });
  }
  desktopBridge?.addEventListener('message', event => {
    const message = event.data;
    if (!nativeReply || nativeReply.request !== message?.request_id) return;
    if (message.kind === 'glassbox-liquidation-paths') nativeReply.finish(null, message.paths);
    if (message.kind === 'glassbox-liquidation-drop-error') nativeReply.finish(message.error);
  });
  window.addEventListener('drop', event => {
    highlightDrop(false);
    if (!overTemplate(event)) return;
    event.preventDefault();
    event.stopPropagation();
    const files = [...event.dataTransfer.files];
    void operate('正在读取清算图片…', async () => {
      if (files.length !== 1) throw Error('请一次拖入一张图片。');
      const paths = await desktopTemplatePaths(files);
      if (!Array.isArray(paths) || paths.length !== 1) throw Error('请从资源管理器拖入一张本机图片。');
      await loadTemplate(paths[0]);
    });
  }, true);
})();
