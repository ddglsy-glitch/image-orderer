'use strict';

// Display the server's proposed slots. Re-sorting here would duplicate its
// filename, source-identity and color recovery rules.
function showReorderReview(review) {
  const main = review.changes.filter(row => row.slot === 'MAIN');
  const other = review.changes.filter(row => row.slot !== 'MAIN');
  const box = $('drop-conflicts');
  const title = $('drop-title');
  const lines = ['新任务会从每个颜色的第一格连续排列。原草稿保留，原图不会移动。'];
  if (review.previous_colors) {
    lines.push('处理范围从「' + (review.previous_colors.join('、') || '未选择颜色') + '」改为全部颜色。');
  }
  if (review.previous_product !== review.product) {
    lines.push('款号变更　' + (review.previous_product || '待确认') + ' → ' + (review.product || '待确认'));
  }
  if (review.catalog_changed) lines.push('新任务将使用不同版本的商品报告。');
  if (review.changed_files.length || review.missing_files.length) {
    lines.push('新任务将使用当前目录中的文件。若要继续原草稿，请先恢复原文件。');
  }
  if (review.unplaced.length) {
    lines.push('离开槽位的图片共 ' + review.unplaced.length + ' 张，之后执行整理时会移入备用目录。');
  }
  title.textContent = main.length ? '有 ' + main.length + ' 个颜色的主图会改变' : '核对重新排列后的变化';
  $('drop-summary').textContent = lines.join('\n');
  $('drop-new').textContent = '确认新排图';
  box.replaceChildren();
  const format = names => names.length ? names.join('、') : '空位';
  function list(rows) {
    const ul = document.createElement('ul');
    ul.className = 'review-files';
    for (const row of rows) {
      const li = document.createElement('li');
      const source = row.from_slots.length ? '（原 ' + row.from_slots.join('、') + '）' : '';
      li.textContent = row.color + ' · ' + row.slot + '　' + format(row.before) + ' → ' + format(row.after) + source;
      ul.append(li);
    }
    return ul;
  }
  if (review.changed_files.length || review.missing_files.length) {
    const warning = document.createElement('div');
    warning.className = 'scope-comparison warning plain-summary';
    const lines = review.changed_files.map(row => {
      const changes = [row.content_changed && '内容', row.identity_changed && '文件身份'].filter(Boolean);
      return row.file + '（' + changes.join('和') + '已变化）';
    });
    if (review.missing_files.length) lines.push('上次已入槽，本次未找到　' + review.missing_files.join('、'));
    warning.textContent = lines.join('\n');
    box.append(warning);
  }
  if (main.length) {
    const warning = document.createElement('div');
    warning.className = 'scope-comparison warning';
    warning.append(list(main));
    box.append(warning);
  }
  if (review.unplaced.length) {
    const displaced = document.createElement('p');
    displaced.className = 'scope-comparison warning plain-summary';
    displaced.textContent = '将转为额外图　' + review.unplaced.join('、');
    box.append(displaced);
  }
  if (other.length) {
    const details = document.createElement('details');
    details.className = 'review-group';
    details.open = !main.length || other.length <= 4;
    const summary = document.createElement('summary');
    summary.textContent = '附图位置变化 · ' + other.length + ' 处';
    details.append(summary, list(other));
    box.append(details);
  }
  const check = document.createElement('input');
  check.type = 'checkbox';
  check.id = 'confirm-reorder';
  check.onchange = () => { $('drop-new').disabled = !check.checked; };
  const label = document.createElement('label');
  label.append(check, ' 我已核对变化，仍要创建新排图');
  box.append(label);
  title.setAttribute('aria-live', 'polite');
  $('drop-dialog').scrollTop = 0;
}
