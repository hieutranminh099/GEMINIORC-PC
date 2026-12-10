// Verify timestamp parsing/formatting and letterbox/pillarbox ROI content-rect mapping.
const { readFileSync } = require('node:fs');
const { runInNewContext } = require('node:vm');
const assert = require('node:assert/strict');

const source = readFileSync(require('node:path').join(__dirname, '../windows-server/personal-video/app.js'), 'utf8');
const slice = source.slice(source.indexOf('function parseTimestampMs'), source.indexOf('async function loadCaptions'));
const scope = {};
runInNewContext(slice + '\nglobalThis.exports={parseTimestampMs,formatTimestamp,computeContentRect,clampRoi};', scope);
const { parseTimestampMs, formatTimestamp, computeContentRect, clampRoi } = scope.exports;

// Timestamp parsing (mm:ss, hh:mm:ss, decimals, seconds, invalid)
assert.equal(parseTimestampMs('01:25'), 85000);
assert.equal(parseTimestampMs('01:25.5'), 85500);
assert.equal(parseTimestampMs('1:02:03'), 3723000);
assert.equal(parseTimestampMs('12.345'), 12345);
assert.equal(parseTimestampMs('00:60'), null);
assert.equal(parseTimestampMs('abc'), null);
assert.equal(formatTimestamp(85000), '01:25');
assert.equal(formatTimestamp(85500), '01:25.5');
assert.equal(formatTimestamp(3723000), '1:02:03');

// Portrait 9:16 inside landscape 400x300 stage -> pillarboxed horizontally
const portrait = computeContentRect(400, 300, 1080, 1920);
assert.ok(Math.abs(portrait.height - 300) < 0.01);
assert.ok(Math.abs(portrait.width - 168.75) < 0.01);
assert.ok(Math.abs(portrait.x - (400 - 168.75) / 2) < 0.01);
assert.equal(portrait.y, 0);

// Landscape 16:9 inside square 300x300 stage -> letterboxed vertically
const landscape = computeContentRect(300, 300, 1920, 1080);
assert.ok(Math.abs(landscape.width - 300) < 0.01);
assert.ok(Math.abs(landscape.height - 168.75) < 0.01);
assert.equal(landscape.x, 0);
assert.ok(Math.abs(landscape.y - (300 - 168.75) / 2) < 0.01);

// Clamping enforces bounds [0,1] and min size 0.02
assert.deepEqual(Array.from(clampRoi([-0.2, 0.99, 1.5, 1.0])), [0, 0.98, 1, 1]);
assert.deepEqual(Array.from(clampRoi([0.5, 0.5, 0.501, 0.501])), [0.5, 0.5, 0.52, 0.52]);
