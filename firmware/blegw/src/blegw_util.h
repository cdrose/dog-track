// blegw - small helpers shared by the firmware modules (hex/UUID/MAC parsing and formatting, JSON
// string escaping, bounded string building, URL redaction).
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define NODE_NTP_DEFAULT "pool.ntp.org"

// One hex digit, or -1.
int util_hexval(char c);

// Hex digits into bytes, in the order written. Separators ':', '-' and ' ' are skipped. Returns the
// byte count, or -1 on a non-hex character, an odd digit count or more than max bytes.
int util_parse_hex(const char *s, uint8_t *out, int max);

// A 16-bit ("2a19", "0x2A19") or 128-bit ("20130001-0719-4b6e-be5d-158ab92fa5a4") UUID, as printed:
// be[0] is the most significant byte. Returns 2 or 16, or -1. Callers reverse it for the on-air
// (little-endian) order where they need that.
int util_parse_uuid(const char *s, uint8_t be[16]);

// "AA:BB:CC:DD:EE:FF" exactly (17 characters), printed order.
bool util_parse_mac(const char *s, uint8_t out[6]);

// mac in printed order -> "AA:BB:CC:DD:EE:FF". out must hold 18 bytes.
void util_fmt_mac(char *out, const uint8_t mac[6]);

// n bytes -> 2n upper-case hex digits plus a terminator. out must hold 2n+1 bytes.
void util_hex(char *out, const uint8_t *d, int n);

// Copy in to out as the contents of a JSON string (quotes, backslashes and control characters
// escaped), truncating to fit. Returns the length written.
size_t util_json_escape(char *out, size_t len, const char *in);

// snprintf at buf+o that never moves o past the end: returns the new offset, at most len-1. A result
// of len-1 means the output was (probably) truncated.
size_t util_appendf(char *buf, size_t len, size_t o, const char *fmt, ...) __attribute__((format(printf, 4, 5)));

// A URL/URI safe to log or report: drops any "user:password@" and everything from '?' or '#'.
void util_redact_url(char *out, size_t len, const char *url);
