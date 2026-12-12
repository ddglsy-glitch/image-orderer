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

for (const version of ['v3', 'v31', 'v32']) {
  const retained = require(path.join(assets, 'order-model-' + version + '.js'));
  test(version + ' swaps a colored extra into an occupied slot and returns its occupant to the source color', () => {
    const scope = {mode: 'colors', colors: ['Red', 'Blue']};
    const files = [image('extra', 'Red', null), image('at-slot', 'Blue', 2), image('other', 'Green', 1)];
    assert.deepEqual(retained.drop(files, 'extra', 'Blue', 2, 'swap', scope), [
      image('extra', 'Blue', 2), image('at-slot', 'Red', null), files[2],
    ]);
    assert.deepEqual(files[0], image('extra', 'Red', null));
    assert.deepEqual(files[1], image('at-slot', 'Blue', 2));

    for (const color of [null, '']) {
      const unassigned = [image('extra', color, null), files[1]];
      assert.deepEqual(retained.drop(unassigned, 'extra', 'Blue', 2, 'swap'), [
        image('extra', 'Blue', 2), image('at-slot', 'Blue', null),
      ]);
    }
  });
}

test('moving a colored extra across boards requires both colors in scope and preserves insert behavior', () => {
  const files = [image('extra', 'Red', null), image('at-slot', 'Blue', 2)];
  for (const color of ['Red', 'Blue']) {
    assert.throws(() => model.drop(files, 'extra', 'Blue', 2, 'swap', {mode: 'colors', colors: [color]}), /范围/);
  }
  assert.deepEqual(model.drop(files, 'extra', 'Blue', 2), [
    image('extra', 'Blue', 2), image('at-slot', 'Blue', 3),
  ]);
});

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

test('a legacy layout can resolve one duplicate at a time only in all-color mode', () => {
  const all={mode:'all',colors:[]};
  const oneColor={mode:'colors',colors:['Light Blue']};
  const old=[image(1,'Light Blue',1),image(2,'LightBlue',1),image(3,'Light Blue',2),image(4,'LightBlue',2),image(5,'Blue',1)];
  assert.throws(()=>model.drop(old,2,'Light Blue',3,'insert',oneColor,true),/同色位置已被占用/);
  assert.throws(()=>model.drop(old,2,'Light Blue',3,'insert',all),/同色位置已被占用/);
  const first=model.drop(old,2,'Light Blue',3,'insert',all,true);
  assert.deepEqual(first.map(f=>f.position),[1,3,2,2,1]);
  assert.deepEqual(first[3],old[3]);
  assert.deepEqual(first[4],old[4]);
  const second=model.drop(first,4,'Light Blue',4,'insert',all,true);
  assert.deepEqual(model.validate(second).map(f=>f.position),[1,3,2,4,1]);
  assert.throws(()=>model.validateEdit(first,old,all,true),/逐步减少/);
});

test('repairs never replace an unresolved duplicate member or move a duplicate group to a new slot', () => {
  const all={mode:'all',colors:[]};
  const old=[image(1,'Light Blue',1),image(2,'LightBlue',1),image(3,'Light Blue',2),image(4,'LightBlue',2),image(5,'Blue',1)];
  const replace=[image(1,'Light Blue',1),image(2,'LightBlue',2),image(3,'Light Blue',2),image(4,'LightBlue',4),old[4]];
  const relocate=[image(1,'Light Blue',1),image(2,'LightBlue',2),image(3,'Light Blue',3),image(4,'LightBlue',3),old[4]];
  for(const invalid of [replace,relocate,old])assert.throws(()=>model.validateEdit(old,invalid,all,true),/逐步减少/);
});
