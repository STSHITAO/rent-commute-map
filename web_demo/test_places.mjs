import test from 'node:test';
import assert from 'node:assert/strict';
import { describePoint, searchPlaces } from './static/places.js';

const p = Object.freeze({ lat: 32, lng: 118.8 });
const gate = { lat: 32.0003, lng: 118.8, name: '花园东门', type: '校门' };
const net = {
  stations: { x: { lat: 32, lng: 118.79, name: '中心' } },
  places: [gate],
  groups: {
    road: [
      {
        name: '花园路',
        west: 118.799,
        east: 118.801,
        south: 32,
        north: 32,
        rings: [
          [
            [118.799, 32],
            [118.801, 32],
          ],
        ],
      },
    ],
  },
};

test('a map click is described by nearby references without snapping it', () => {
  const result = describePoint(p, net);
  assert.equal(result.name, '花园东门附近');
  assert.equal(result.road.name, '花园路');
  assert.ok(result.road.d < 1);
  assert.ok(result.choices.some((g) => g.type === '校门' && g.d > 30));
  assert.ok(result.station.d > 900);
  assert.deepEqual(p, { lat: 32, lng: 118.8 });
});

test('street, station bearing and coordinates are explicit fallbacks', () => {
  assert.equal(describePoint(p, { ...net, places: [] }).name, '花园路附近');
  assert.match(describePoint(p, { ...net, groups: {}, places: [] }).name, /中心地铁站东侧约\d+ 米/);
  assert.match(describePoint(p, { stations: {}, places: [], groups: {} }).name, /32\.0000/);
});

test('search keeps authoritative coordinates and separate same-name landmarks', () => {
  const official = { name: '花园东门', point: p };
  const hits = searchPlaces(
    [{ name: '花园东门站', point: p }, official],
    [gate, { ...gate, lng: 118.86 }],
    '花园东门',
  );
  assert.equal(hits[0], official);
  assert.equal(hits.length, 3);
  assert.equal(hits[1].point.lng, 118.86);
});
