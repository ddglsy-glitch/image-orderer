const assert = require('node:assert/strict');
const path = require('node:path');
const test = require('node:test');

const assets = path.resolve(process.argv[2] || path.join(
  __dirname, '../app/assets'
));
const model = require(path.join(assets, 'order-model-v32.js'));

function image(id, color, position) {
  return {id, color, position, supported:true};
}

test('case, width and whitespace are equivalent spellings', () => {
  assert.equal(model.sameColor('Ｇｒｅｙ Purple', 'Greypurple'), true);
  assert.equal(model.sameColor('Grey\u0085Purple', 'Greypurple'), true);
  assert.equal(model.sameColor('Grey-Purple', 'Greypurple'), false);
});

test('moving the seventh image away and back preserves the six other positions', () => {
  const files = Array.from({length:7}, (_, i) => image(i + 1, i < 6 ? 'Greypurple' : 'GreyPurple', i + 1));
  assert.deepEqual(model.drop(files, 7, 'Greypurple', 7), files);
  const away = model.appendToColor(files, 7, 'Blue');
  const back = model.appendToColor(away, 7, 'GREY PURPLE');
  assert.deepEqual(back.slice(0, 6), files.slice(0, 6));
  assert.deepEqual(back[6], image(7, 'GREY PURPLE', 7));
});

test('scope includes spelling aliases and keeps punctuation distinct', () => {
  const scope = {mode:'colors', colors:['Greypurple']};
  assert.equal(model.allows(scope, 'Grey Purple'), true);
  assert.equal(model.allows(scope, 'Grey-Purple'), false);
  const files = [image(1, 'Greypurple', 1), image(2, 'Grey-Purple', 2)];
  assert.deepEqual(model.clear(files, 'GreyPurple', scope).map(f => f.position), [null, 2]);
});

test('distinct color labels have independent slots even if the mapping keys coincide', () => {
  const files = [image(1, 'Greypurple', 1), image(2, 'Grey-Purple', 1)];
  assert.equal(model.validate(files), files);
  assert.throws(() => model.validate([image(1, 'Greypurple', 1), image(2, 'Grey Purple', 1)]), /同色位置已被占用/);
});
