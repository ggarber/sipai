# RFC 4475 SIP torture test messages

The `.dat` files are the bit-exact test messages from
[RFC 4475, Appendix A](https://www.rfc-editor.org/rfc/rfc4475#appendix-A), one per test case in section 3.
`tests/test_rfc4475.py` sends each one to a `SIPServer` over TCP and checks the response a user agent
server should give.

They were extracted from the RFC text with:

```bash
curl -sSL https://www.rfc-editor.org/rfc/rfc4475.txt |
  perl -MMIME::Base64 -ne 'if (/-- BEGIN MESSAGE ARCHIVE --/ .. /-- END MESSAGE ARCHIVE --/) { $b .= $_ if m/^\s*[^\s]+\s*$/ } END { print decode_base64($b) }' |
  tar -xzf - -C tests/rfc4475
```

The archive also holds `test.dat`, which no test case in the RFC uses; it is left out.
`.gitattributes` marks the files as binary so their CRLF line endings survive checkout.
