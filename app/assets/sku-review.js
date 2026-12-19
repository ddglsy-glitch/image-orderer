(() => {
  const dialog = $('sku-review-dialog');
  const confirm = $('sku-review-ok');
  dialog.addEventListener('input', () => { dialog.dataset.edited = 'true'; });
  let staged = null;

  function element(tag, text) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function textField(label, value = '') {
    const input = element('input');
    input.type = 'text';
    input.placeholder = label;
    input.setAttribute('aria-label', label);
    input.value = value;
    return input;
  }

  function problemRow(item) {
    const row = element('div');
    row.className = 'sku-choice';
    const info = element('div');
    info.append(element('b', [item.color, item.size].filter(Boolean).join(' / ') || '待确认款色'));
    info.append(element('small', item.reason));
    for (const candidate of item.candidates) {
      const label = [candidate.sku, candidate.asin].filter(Boolean).join('　');
      info.append(element('small', label + (candidate.covered ? '（正常子体已覆盖）' : '')));
    }
    const color = textField('对应颜色', item.color);
    color.setAttribute('list', 'sku-color-list');
    const action = element('select');
    action.setAttribute('aria-label', '处理方式');
    action.add(new Option('暂缓，稍后补', 'later'));
    for (const candidate of item.candidates) {
      if (/^[A-Z0-9]{10}$/.test(candidate.asin)) {
        action.add(new Option(candidate.asin, candidate.asin));
      }
    }
    action.add(new Option('手动填 ASIN', 'manual'));
    action.add(new Option('确认忽略此项', 'ignore'));
    if (item.candidates.length && item.candidates.every(c => c.covered)) action.value = 'ignore';
    const asin = textField('输入 ASIN');
    asin.disabled = true;
    action.onchange = () => {
      asin.disabled = action.value !== 'manual';
      asin.value = /^[A-Z0-9]{10}$/.test(action.value) ? action.value : '';
      if (!asin.disabled) asin.focus();
    };
    row.append(info, color, action, asin);
    $('sku-review-list').append(row);
    return {item, action, color, asin};
  }

  function parseRows(text, product) {
    const rows = [];
    const lines = text.split(/\r?\n/);
    for (const [index, line] of lines.entries()) {
      if (!line.trim()) continue;
      const fields = line.split(/[\t,，]/).map(field => field.trim());
      if (!rows.length && /^(款号|图片颜色|颜色|sku|color|image color)$/i.test(fields[0]) && /asin$/i.test(fields.at(-1))) continue;
      if (fields.length === 4 && fields[0] !== product) {
        throw Error('粘贴的第 ' + (index + 1) + ' 行款号与 ' + product + ' 不符。');
      }
      if (![2, 3, 4].includes(fields.length)) {
        throw Error('第 ' + (index + 1) + ' 行请填写颜色和 ASIN，或粘贴款号、颜色、尺码和 ASIN 四列。');
      }
      rows.push({color: fields.length === 4 ? fields[1] : fields[0],
                 size: fields.length >= 3 ? fields.at(-2) : '', asin: fields.at(-1).toUpperCase()});
    }
    return rows;
  }

  function displaySource(rows) {
    const details = $('sku-source');
    details.open = false;
    details.hidden = !rows.length;
    $('sku-source-rows').replaceChildren(...rows.map(item => {
      const row = element('tr');
      const status = !item.usable ? '（报告异常）' : item.sku_role === 'review' ? '（待核对）' : '';
      for (const value of [item.seller_sku + status, item.color, item.size, item.asin])
        row.append(element('td', value || '—'));
      return row;
    }));
  }

  function displayMapping(mapping, delivered) {
    const list = $('sku-assigned');
    list.replaceChildren();
    for (const [color, asins] of Object.entries(mapping)) {
      const section = element('div');
      section.append(element('b', color + '　'));
      for (const asin of asins) {
        const label = element('label');
        const checkbox = element('input');
        checkbox.type = 'checkbox';
        checkbox.value = asin;
        checkbox.checked = true;
        checkbox.disabled = delivered.includes(asin);
        label.append(checkbox, asin + (checkbox.disabled ? '（已生成）' : ''));
        section.append(label);
      }
      list.append(section);
    }
    $('sku-existing').hidden = list.children.length === 0;
    $('sku-existing').open = false;
  }

  function selection(data, view, choices) {
    const answers = {};
    const extra = parseRows($('sku-paste').value, view.product);
    for (const {item, action, color, asin} of choices) {
      if (action.value === 'later') {
        const matching = extra.filter(row => row.size && row.size.toUpperCase() === item.size.toUpperCase()
          && M.sameColor(row.color, item.color));
        if (matching.length > 1) throw Error('同一颜色和尺码有多条补录，请核对 ' + item.color + ' ' + item.size);
        if (matching.length === 1) answers[item.id] = matching[0];
      } else if (action.value === 'ignore') {
        answers[item.id] = {skip: true};
      } else {
        answers[item.id] = {color: color.value.trim(), asin: asin.value.trim().toUpperCase()};
      }
    }
    const remove = [...$('sku-assigned').querySelectorAll('input:not(:checked)')].map(input => input.value);
    return {...data, token: view.token, answers, extra, remove,
            save: !data.session_id || $('sku-save').checked,
            parent_asin: $('sku-parent-line').hidden ? '' : $('sku-parent').value.trim()};
  }

  async function review(data) {
    const view = await api('/api/sku-review', data);
    if (!view.needed) return null;
    if (dialog.open) throw Error('请先完成当前 ASIN 核对。');
    const standalone = !data.session_id;
    const manual = data.manual && !standalone;
    const loaded = Object.entries(view.mapping)
      .filter(([color]) => standalone || manual || view.colors.some(label => M.sameColor(label, color)))
      .flatMap(([, asins]) => asins).filter(asin => !view.delivered.includes(asin));
    $('sku-review-title').textContent = view.product + (data.resume_task ? '　补生成' :
      view.manual_only ? '　需要手动映射' : '　核对 ASIN');
    $('sku-review-info').textContent = [
      view.manual_only ? '此款有多个相似的颜色名称，无法可靠区分。请按实物核对原始 SKU，只填写需要出图的颜色和子 ASIN。\n' : '',
      view.manual_only && view.source_rows.some(row => /-T02(?:-|$)/i.test(row.seller_sku))
        ? '这款含 T02，请确认对应尺码使用哪个 ASIN。\n' : '',
      '已匹配 ' + loaded.length + ' 个子 ASIN，待确认 ' + view.pending.length + ' 项。',
      data.resume_task ? '只补生成上次缺少的 ASIN。' : '',
      standalone ? '保存后重新核对整款。' : '暂缓的项目可在本批生成后补齐。',
      view.saved ? '已载入该款保存的映射。' : '',
    ].join('');
    displaySource(view.source_rows || []);
    const missing = view.manual_only ? view.pending.map(item => item.color).filter(Boolean) : [];
    $('sku-photo-labels').textContent = [
      view.colors.length ? '本次有图的颜色　' + view.colors.join('、') : '',
      missing.length && loaded.length ? '尚未填写　' + missing.join('、') : '',
    ].filter(Boolean).join('\n');
    $('sku-color-list').replaceChildren(...view.colors.map(c => new Option(c, c)));
    $('sku-review-list').replaceChildren();
    // For an ambiguous style, only pasted or typed rows can select a child.
    const choices = view.manual_only ? [] : view.pending.map(problemRow);
    displayMapping(view.mapping, view.delivered);
    $('sku-parent-line').hidden = !standalone && !manual;
    $('sku-parent').value = view.parent_asin || '';
    $('sku-parent').readOnly = Boolean(view.parent_asin);
    $('sku-save-line').hidden = standalone;
    $('sku-save').checked = false;
    $('sku-paste').value = '';
    $('sku-entry').open = view.manual_only || (!loaded.length && !choices.length) || manual;
    const error = $('sku-review-error');
    error.hidden = true;
    confirm.textContent = standalone ? '保存并重新核对' : manual ? '应用到本款' :
      data.resume_task ? '预览补生成' : '预览已确认部分';
    confirm.disabled = false;
    $('sku-back').textContent = view.manual_only ? '暂时跳过' : '返回';
    $('sku-back').disabled = false;
    delete dialog.dataset.edited;
    dialog.showModal();
    dialog.scrollTop = 0;
    return new Promise(resolve => {
      let result = false;
      dialog.oncancel = event => { if (confirm.disabled) event.preventDefault(); };
      $('sku-back').onclick = () => dialog.close();
      dialog.onclose = () => {
        confirm.onclick = null;
        resolve(result);
      };
      confirm.onclick = async () => {
        error.hidden = true;
        confirm.disabled = $('sku-back').disabled = true;
        try {
          result = await api('/api/sku-choose', selection(data, view, choices));
          dialog.close();
        } catch (e) {
          error.textContent = e.message;
          error.hidden = false;
          error.scrollIntoView({block: 'center'});
        } finally {
          confirm.disabled = $('sku-back').disabled = false;
        }
      };
    });
  }

  window.reviewSkuOutput = async data => {
    if (staged && staged.session_id === data.session_id && staged.revision === data.revision &&
        staged.job === S.job?.task_id) {
      return staged.review_id;
    }
    staged = null;
    if (!S.session.product) throw Error('请先确认款号。报告里找不到这款时，输入款号后点「调整 ASIN」。');
    const result = await review(data);
    return result === false ? false : result?.review_id;
  };

  window.reviewLiquidationProduct = async product => Boolean(await review({product, manual: true}));

  window.resumePendingMappings = async job => {
    const owner = S.session;
    if (!owner || S.working) return;
    await flush();
    if (S.session !== owner) return;
    const request = {session_id: owner.session_id, revision: owner.revision,
                     resume_task: job?.task_id || owner.pending_sku_task};
    if (!request.resume_task) throw Error('请打开有待补项的最近任务。');
    const result = await review(request);
    if (!result || S.session !== owner) return;
    if (result.complete) {
      await loadSession(owner.session_id);
      await recent(true);
      notice('待补项已核对完毕，本次没有新增 ASIN。');
      return;
    }
    const plan = await api('/api/sku-resume', {...request, review_id: result.review_id});
    if (owner === S.session) showSlotPreview(plan);
  };
  $('sku-manual-button').onclick = guarded(async () => {
    const owner = S.session;
    if (!owner || S.working) return;
    await flush();
    if (owner !== S.session) return;
    const product = $('sku-input').value.trim();
    if (!product) throw Error('请先在款号框输入需要补录的款号。');
    if (owner.product && owner.product !== product) throw Error('请先点击「确认款号」再调整。');
    const request = {product, session_id: owner.session_id, revision: owner.revision,
                     scope: {mode: 'all', colors: []}, manual: true};
    const result = await review(request);
    if (!result || owner !== S.session) return;
    owner.revision = result.revision;
    owner.product = $('sku-input').value = result.product;
    staged = {session_id: owner.session_id, job: S.job?.task_id, ...result};
    render();
    notice($('sku-save').checked ? '已为本报告保存该款映射。' : '已应用到当前排图。调整排图后请重新核对。');
  });
  $('sku-resume-button').onclick = guarded(() => window.resumePendingMappings());
})();
