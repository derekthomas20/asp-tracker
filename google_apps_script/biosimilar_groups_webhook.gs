/**
 * Lets the automatic update add new biosimilars to the biosimilar_groups
 * sheet (scripts/sync_groups.py). This is Google Apps Script, not Python:
 * it runs inside Google Sheets, attached to that one sheet.
 *
 * What it does: accepts a POST with a password and a list of rows, and
 * appends each row whose HCPCS code is not in the sheet yet. It never
 * changes or deletes an existing row, and it reads nothing but the sheet's
 * hcpcs column.
 *
 * One-time setup (about 5 minutes):
 *  1. Open the biosimilar_groups Google Sheet. Extensions > Apps Script.
 *  2. Delete what is in the editor, paste this whole file, and Save.
 *  3. Project Settings (gear icon) > Script Properties > Add script property:
 *       Property: TOKEN    Value: a long random password you make up
 *     (for example from a password manager; 30+ letters and numbers).
 *  4. Deploy > New deployment > Select type: Web app.
 *       Execute as: Me.   Who has access: Anyone.
 *     Click Deploy, allow access when Google asks, and copy the Web app URL.
 *     ("Anyone" only lets someone send a request; without the password the
 *     script refuses it and changes nothing.)
 *  5. On GitHub: repository Settings > Secrets and variables > Actions >
 *     New repository secret, twice:
 *       GROUPS_SHEET_WEBHOOK = the Web app URL from step 4
 *       GROUPS_SHEET_TOKEN   = the password from step 3
 *
 * If you edit this script later, use Deploy > Manage deployments > Edit >
 * Version: New version, so the same URL keeps working.
 */

// The sheet tab scripts/fetch_groups.py downloads (gid in its URL).
var SHEET_GID = 2099057208;

function doPost(e) {
  var lock = LockService.getScriptLock();
  lock.waitLock(30000);
  try {
    var body = JSON.parse(e.postData.contents);
    var token = PropertiesService.getScriptProperties().getProperty("TOKEN");
    if (!token || body.token !== token) return reply({ ok: false, error: "wrong or missing password" });

    var sheet = SpreadsheetApp.getActiveSpreadsheet().getSheets().filter(function (s) {
      return s.getSheetId() === SHEET_GID;
    })[0];
    if (!sheet) return reply({ ok: false, error: "sheet tab " + SHEET_GID + " not found" });

    var values = sheet.getDataRange().getValues();
    var header = values[0].map(function (h) { return String(h).trim(); });
    var expected = body.columns || [];
    if (header.join(",") !== expected.join(",")) {
      return reply({ ok: false, error: "the sheet's columns are " + header.join(",") });
    }
    var hcpcsCol = header.indexOf("hcpcs");
    var have = {};
    values.slice(1).forEach(function (r) { have[String(r[hcpcsCol]).trim()] = true; });

    var added = [];
    (body.rows || []).forEach(function (row) {
      var code = String(row.hcpcs || "").trim();
      if (!/^[A-Z0-9]{5}$/.test(code) || have[code]) return;
      var line = header.map(function (h) { return String(row[h] == null ? "" : row[h]); });
      var range = sheet.getRange(sheet.getLastRow() + 1, 1, 1, header.length);
      range.setNumberFormat("@");  // plain text: nothing is read as a formula or a date
      range.setValues([line]);
      have[code] = true;
      added.push(code);
    });
    return reply({ ok: true, added: added });
  } finally {
    lock.releaseLock();
  }
}

function reply(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
