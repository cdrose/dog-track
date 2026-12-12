// Small shared helpers. See blegw_util.h.

#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include "blegw_util.h"

int util_hexval(char c)
{
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

int util_parse_hex(const char *s, uint8_t *out, int max)
{
    int n = 0, hi = -1;
    for (; *s; s++) {
        if (*s == ':' || *s == '-' || *s == ' ')
            continue;
        int v = util_hexval(*s);
        if (v < 0)
            return -1;
        if (hi < 0) {
            hi = v;
        } else {
            if (n >= max)
                return -1;
            out[n++] = (uint8_t)(hi << 4 | v);
            hi = -1;
        }
    }
    return hi < 0 ? n : -1;
}

int util_parse_uuid(const char *s, uint8_t be[16])
{
    if (s[0] == '0' && (s[1] == 'x' || s[1] == 'X'))
        s += 2;
    int n = util_parse_hex(s, be, 16);
    return n == 2 || n == 16 ? n : -1;
}

bool util_parse_mac(const char *s, uint8_t out[6])
{
    if (strlen(s) != 17)
        return false;
    for (int i = 0; i < 6; i++) {
        int h = util_hexval(s[3 * i]), l = util_hexval(s[3 * i + 1]);
        if (h < 0 || l < 0 || (i < 5 && s[3 * i + 2] != ':'))
            return false;
        out[i] = (uint8_t)(h << 4 | l);
    }
    return true;
}

void util_fmt_mac(char *out, const uint8_t m[6])
{
    snprintf(out, 18, "%02X:%02X:%02X:%02X:%02X:%02X", m[0], m[1], m[2], m[3], m[4], m[5]);
}

void util_hex(char *out, const uint8_t *d, int n)
{
    static const char digits[] = "0123456789ABCDEF";
    for (int i = 0; i < n; i++) {
        out[2 * i] = digits[d[i] >> 4];
        out[2 * i + 1] = digits[d[i] & 15];
    }
    out[2 * n] = 0;
}

size_t util_json_escape(char *out, size_t len, const char *in)
{
    size_t o = 0;
    if (!len)
        return 0;
    for (; in && *in; in++) {
        unsigned char c = (unsigned char)*in;
        char esc[8];
        int n;
        if (c == '"' || c == '\\')
            n = snprintf(esc, sizeof esc, "\\%c", c);
        else if (c < 0x20)
            n = snprintf(esc, sizeof esc, "\\u%04x", c);
        else
            esc[0] = (char)c, esc[1] = 0, n = 1;
        if (o + n >= len)
            break;
        memcpy(out + o, esc, n);
        o += n;
    }
    out[o] = 0;
    return o;
}

size_t util_appendf(char *buf, size_t len, size_t o, const char *fmt, ...)
{
    if (!len)
        return 0;
    if (o >= len - 1)
        return len - 1;
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(buf + o, len - o, fmt, ap);
    va_end(ap);
    if (n < 0)
        return o;
    o += (size_t)n;
    return o < len - 1 ? o : len - 1;
}

void util_redact_url(char *out, size_t len, const char *url)
{
    if (!len)
        return;
    out[0] = 0;
    if (!url)
        return;
    const char *rest = url;
    const char *scheme = strstr(url, "://");
    size_t o = 0;
    if (scheme) {
        rest = scheme + 3;
        o = (size_t)(rest - url) < len - 1 ? (size_t)(rest - url) : len - 1;
        memcpy(out, url, o);
    }
    // userinfo: everything up to the last '@' before the end of the authority
    size_t auth_len = strcspn(rest, "/?#");
    for (size_t i = auth_len; i > 0; i--)
        if (rest[i - 1] == '@') {
            rest += i;
            break;
        }
    size_t keep = strcspn(rest, "?#");
    if (o + keep > len - 1)
        keep = len - 1 - o;
    memcpy(out + o, rest, keep);
    out[o + keep] = 0;
}
