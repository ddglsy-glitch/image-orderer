const assert = require('node:assert/strict');
const path = require('node:path');
const test = require('node:test');

const assets = path.resolve(process.env.IMAGE_ORDERER_TEST_ASSETS || path.join(
  __dirname, '../app/assets'
));
const model = require(path.join(assets, 'order-model-v32.js'));

function image(id, color, position) {
  return {id, color, position, supported:true};
}

test('Python keys drive scope and a move inside the same color', () => {
  model.registerColorKeys([
    ['Straße','strasse','strasse'],
    ['STRASSE','strasse','strasse'],
    ['Σ','σ','σ'],
    ['ς','σ','σ'],
  ]);
  assert.equal(model.knowsColor('STRASSE'), true);
  assert.equal(model.knowsColor('strasse'), false);
  assert.equal(model.sameColor('Straße','STRASSE'), true);
  assert.equal(model.sameColor('Σ','ς'), true);
  const scope = {mode:'colors', colors:['Straße']};
  const files = [image(1,'STRASSE',1), image(2,'STRASSE',2)];
  const moved = model.drop(files, 1, 'Straße', 3, 'insert', scope);
  assert.equal(moved[0].position, 3);
  assert.equal(moved[1].position, 2);
  assert.equal(model.allows(scope, 'STRASSE'), true);
  assert.equal(model.appendTarget(files, 1, 'Straße', scope).unchanged, true);
});

test('punctuation separates layout slots while retaining the shared mapping key', () => {
  model.registerColorKeys([
    ['Straße-Grün','strasse-grün','strassegrün'],
    ['STRASSE GRÜN','strassegrün','strassegrün'],
  ]);
  assert.equal(model.sameColor('Straße-Grün','STRASSE GRÜN'), false);
  const files = [image(1,'Straße-Grün',3), image(2,'STRASSE GRÜN',3)];
  assert.equal(model.key(files[0].color), model.key(files[1].color));
  assert.equal(model.validate(files), files);
});
