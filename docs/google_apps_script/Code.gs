/**
 * Prism Post — Transactional Email Relay (Google Apps Script Web App)
 *
 * Security & Deployment Settings:
 *   1. Open script.google.com and create a standalone Apps Script project.
 *   2. Paste this file into Code.gs.
 *   3. In Project Settings -> Script Properties, add:
 *        Key:   PRISM_EMAIL_SECRET
 *        Value: <same 32+ char random secret configured in Railway APPS_SCRIPT_EMAIL_SECRET>
 *   4. Deploy -> New deployment -> Web app:
 *        Execute as:      Me
 *        Who has access:  Anyone
 *   5. Authorize MailApp permissions once when prompted, then copy the /exec URL
 *      into Railway's APPS_SCRIPT_EMAIL_URL variable with EMAIL_PROVIDER=apps_script.
 */

var MAX_RAW_BODY_CHARS = 16384;
var MAX_SUBJECT_CHARS = 200;
var MAX_BODY_CHARS = 4000;
var MAX_RECIPIENT_CHARS = 254;
var TIMESTAMP_SKEW_SECONDS = 300; // 5-minute replay window
var NONCE_TTL_SECONDS = 360;      // exceeds TIMESTAMP_SKEW_SECONDS to prevent replay
var NONCE_STORE_PROPERTY = "PRISM_USED_NONCES";
var MAX_NONCE_STORE_BYTES = 8000; // stays safely under Apps Script 9 KB per-property limit
var ALLOWED_EMAIL_TYPES = {
  verify_email: true,
  resend_verification: true,
  password_reset: true,
  transactional: true
};

function jsonResponse(obj) {
  return ContentService
    .createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}

function jsonError(code, message) {
  return jsonResponse({ status: "error", code: code, message: message });
}

function sha256Hex(text) {
  var digest = Utilities.computeDigest(
    Utilities.DigestAlgorithm.SHA_256,
    String(text),
    Utilities.Charset.UTF_8
  );
  return digest.map(function (b) {
    return ("0" + (b & 0xff).toString(16)).slice(-2);
  }).join("");
}

function hmacSha256Hex(canonical, secret) {
  var sig = Utilities.computeHmacSha256Signature(
    String(canonical),
    String(secret),
    Utilities.Charset.UTF_8
  );
  return sig.map(function (b) {
    return ("0" + (b & 0xff).toString(16)).slice(-2);
  }).join("");
}

function constantTimeEquals(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) {
    return false;
  }
  var diff = 0;
  for (var i = 0; i < a.length; i++) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

function isValidSingleRecipient(email) {
  if (typeof email !== "string") return false;
  var trimmed = email.trim();
  if (!trimmed || trimmed.length > MAX_RECIPIENT_CHARS) return false;
  if (/[\r\n,;<>]/.test(trimmed)) return false;
  return /^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$/.test(trimmed);
}

function doPost(e) {
  var props = PropertiesService.getScriptProperties();
  var secret = props.getProperty("PRISM_EMAIL_SECRET");
  if (!secret) {
    return jsonError("server_not_configured", "Relay secret is not configured.");
  }

  if (!e || !e.postData || typeof e.postData.contents !== "string") {
    return jsonError("invalid_request", "Missing JSON payload.");
  }
  var raw = e.postData.contents;
  if (!raw || raw.length > MAX_RAW_BODY_CHARS) {
    return jsonError("payload_too_large", "Payload exceeds size limit.");
  }

  var data;
  try {
    data = JSON.parse(raw);
  } catch (err) {
    return jsonError("invalid_json", "Malformed JSON body.");
  }

  if (!data || typeof data !== "object") {
    return jsonError("invalid_request", "Expected JSON object.");
  }

  var to = typeof data.to === "string" ? data.to.trim() : "";
  var subject = typeof data.subject === "string" ? data.subject.trim() : "";
  var body = typeof data.body === "string" ? data.body.trim() : "";
  var emailType = typeof data.email_type === "string" ? data.email_type.trim().toLowerCase() : "";
  var nonce = typeof data.nonce === "string" ? data.nonce.trim() : "";
  var signature = typeof data.signature === "string" ? data.signature.trim().toLowerCase() : "";
  var timestamp = Number(data.timestamp);

  if (!ALLOWED_EMAIL_TYPES[emailType]) {
    return jsonError("invalid_type", "Unsupported email type.");
  }
  if (!isValidSingleRecipient(to)) {
    return jsonError("invalid_recipient", "Invalid recipient address.");
  }
  if (!subject || subject.length > MAX_SUBJECT_CHARS || /[\r\n]/.test(subject)) {
    return jsonError("invalid_subject", "Invalid email subject.");
  }
  if (!body || body.length > MAX_BODY_CHARS) {
    return jsonError("invalid_body", "Invalid email body.");
  }
  if (!/^[A-Za-z0-9_-]{16,64}$/.test(nonce)) {
    return jsonError("invalid_nonce", "Invalid request nonce.");
  }
  if (!isFinite(timestamp) || Math.floor(timestamp) !== timestamp) {
    return jsonError("invalid_timestamp", "Invalid timestamp.");
  }

  var nowSec = Math.floor(Date.now() / 1000);
  if (Math.abs(nowSec - timestamp) > TIMESTAMP_SKEW_SECONDS) {
    return jsonError("expired_timestamp", "Request timestamp expired.");
  }

  if (!/^[0-9a-f]{64}$/.test(signature)) {
    return jsonError("unauthorized", "Invalid signature format.");
  }

  var canonical = [
    String(timestamp),
    nonce,
    emailType,
    to,
    sha256Hex(subject),
    sha256Hex(body)
  ].join("\n");
  var expectedSig = hmacSha256Hex(canonical, secret);

  if (!constantTimeEquals(signature, expectedSig)) {
    return jsonError("unauthorized", "Signature verification failed.");
  }

  var lock = LockService.getScriptLock();
  try {
    lock.waitLock(5000);
  } catch (lockErr) {
    return jsonError("busy", "Relay temporarily busy.");
  }

  try {
    var storeNowSec = Math.floor(Date.now() / 1000);
    var rawStore = props.getProperty(NONCE_STORE_PROPERTY);
    var storedNonces = {};
    if (rawStore !== null && rawStore !== "") {
      var parsedStore = JSON.parse(rawStore);
      if (!parsedStore || typeof parsedStore !== "object" || Array.isArray(parsedStore)) {
        return jsonError("replay_store_error", "Replay protection store invalid.");
      }
      storedNonces = parsedStore;
    }

    // Prune expired nonces before checking and inserting
    var activeNonces = {};
    var storedKeys = Object.keys(storedNonces);
    for (var k = 0; k < storedKeys.length; k++) {
      var existingNonce = storedKeys[k];
      var exp = Number(storedNonces[existingNonce]);
      if (isFinite(exp) && exp > storeNowSec) {
        activeNonces[existingNonce] = exp;
      }
    }

    if (Object.prototype.hasOwnProperty.call(activeNonces, nonce)) {
      return jsonError("replay_detected", "Duplicate request nonce rejected.");
    }

    activeNonces[nonce] = Math.max(storeNowSec, timestamp) + NONCE_TTL_SECONDS;
    var serializedStore = JSON.stringify(activeNonces);
    if (serializedStore.length > MAX_NONCE_STORE_BYTES) {
      return jsonError("replay_store_full", "Replay protection storage capacity exceeded.");
    }

    props.setProperty(NONCE_STORE_PROPERTY, serializedStore);
  } catch (storeErr) {
    return jsonError("replay_store_error", "Replay protection storage failed.");
  } finally {
    lock.releaseLock();
  }

  var remaining = MailApp.getRemainingDailyQuota();
  if (remaining <= 0) {
    return jsonError("quota_exceeded", "Daily Gmail MailApp quota exhausted.");
  }

  try {
    MailApp.sendEmail({
      to: to,
      subject: subject,
      body: body
    });
  } catch (mailErr) {
    var msg = String(mailErr && mailErr.message ? mailErr.message : mailErr);
    if (msg.toLowerCase().indexOf("too many times") !== -1) {
      return jsonError("quota_exceeded", "Daily Gmail MailApp quota exhausted.");
    }
    return jsonError("send_failed", "Mail delivery failed.");
  }

  return jsonResponse({
    status: "success",
    nonce: nonce,
    remaining_quota: Math.max(0, remaining - 1)
  });
}

function doGet() {
  return jsonError("method_not_allowed", "Use HTTPS POST.");
}
