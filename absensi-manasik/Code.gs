var SHEET_ID = '18aBbhgultTo7f9f8H9HeZhdYW2wTFJT0AA9TaG5SHcw';
var SHEET_NAME = 'Absensi';

function doGet(e) {
  var p = (e && e.parameter) || {};
  var action = p.action || 'roster';
  if (action === 'roster') return roster();
  if (action === 'ping') return json({ ok: true });
  if (action === 'set') {
    return setAttendance({ no: p.no, session: p.session, value: p.value === 'true' });
  }
  if (action === 'settas') {
    return setTas({ no: p.no, value: p.value === 'true' });
  }
  if (action === 'setkaryawan') {
    return setKaryawan({ no: p.no, value: p.value });
  }
  if (action === 'add') {
    return addPerson({
      nama: p.nama || '', bin: p.bin || '', porsi: p.porsi || '',
      alamat: p.alamat || '', kel: p.kel || '', kec: p.kec || '',
      status: p.status || 'Urut', kar: p.kar || ''
    });
  }
  return json({ ok: false, error: 'unknown action' });
}

function doPost(e) {
  var body = {};
  try {
    body = JSON.parse(e.postData.contents);
  } catch (err) {
    return json({ ok: false, error: 'bad json' });
  }
  if (body.action === 'set') return setAttendance(body);
  if (body.action === 'settas') return setTas(body);
  if (body.action === 'setkaryawan') return setKaryawan(body);
  if (body.action === 'add') return addPerson(body);
  return json({ ok: false, error: 'unknown action' });
}

function roster() {
  var sh = SpreadsheetApp.openById(SHEET_ID).getSheetByName(SHEET_NAME);
  var last = sh.getLastRow();
  if (last < 2) return json({ ok: true, people: [] });
  var vals = sh.getRange(2, 1, last - 1, 15).getValues();
  var people = [];
  for (var i = 0; i < vals.length; i++) {
    var r = vals[i];
    if (!r[1]) continue;
    people.push({
      no: r[0],
      nama: String(r[1]),
      bin: String(r[2] || ''),
      porsi: String(r[3] || ''),
      alamat: String(r[4] || ''),
      kel: String(r[5] || ''),
      kec: String(r[6] || ''),
      status: String(r[7] || ''),
      att: [r[8] === true, r[9] === true, r[10] === true, r[11] === true, r[12] === true],
      tas: r[13] === true,
      kar: r[14] === true ? true : null
    });
  }
  return json({ ok: true, people: people });
}

function findRowByNo(sh, no) {
  var last = sh.getLastRow();
  var nos = sh.getRange(2, 1, last - 1, 1).getValues();
  for (var i = 0; i < nos.length; i++) {
    if (Number(nos[i][0]) === no) return i + 2;
  }
  return -1;
}

function setAttendance(body) {
  var no = Number(body.no);
  var session = Number(body.session);
  var value = !!body.value;
  if (!no || session < 1 || session > 5) return json({ ok: false, error: 'bad params' });
  var sh = SpreadsheetApp.openById(SHEET_ID).getSheetByName(SHEET_NAME);
  var row = findRowByNo(sh, no);
  if (row === -1) return json({ ok: false, error: 'no not found' });
  sh.getRange(row, 8 + session).setValue(value);
  return json({ ok: true });
}

function setTas(body) {
  var no = Number(body.no);
  var value = !!body.value;
  if (!no) return json({ ok: false, error: 'bad params' });
  var sh = SpreadsheetApp.openById(SHEET_ID).getSheetByName(SHEET_NAME);
  var row = findRowByNo(sh, no);
  if (row === -1) return json({ ok: false, error: 'no not found' });
  sh.getRange(row, 14).setValue(value);
  return json({ ok: true });
}

function setKaryawan(body) {
  var no = Number(body.no);
  var vs = String(body.value);
  if (!no) return json({ ok: false, error: 'bad params' });
  var sh = SpreadsheetApp.openById(SHEET_ID).getSheetByName(SHEET_NAME);
  var row = findRowByNo(sh, no);
  if (row === -1) return json({ ok: false, error: 'no not found' });
  var v = vs === 'true' ? true : '';
  sh.getRange(row, 15).setValue(v);
  return json({ ok: true });
}

function addPerson(body) {
  var sh = SpreadsheetApp.openById(SHEET_ID).getSheetByName(SHEET_NAME);
  var newRow = sh.getLastRow() + 1;
  var newNo = newRow - 1;
  var ks = String(body.kar == null ? '' : body.kar);
  var karV = ks === 'true' ? true : '';
  sh.getRange(newRow, 1, 1, 15).setValues([[
    newNo,
    body.nama || '',
    body.bin || '',
    body.porsi || '',
    body.alamat || '',
    body.kel || '',
    body.kec || '',
    body.status || 'Urut',
    false, false, false, false, false,
    false,
    karV
  ]]);
  return json({ ok: true, no: newNo });
}

function json(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}
