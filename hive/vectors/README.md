# HiveLink v0 测试向量

本目录从 `.dsh-dev/hive-v03-vectors/` 复制而来，供 `hive/selftest.py` 与后续跨端互操作使用。

## 文件

| 文件 | 说明 |
|---|---|
| `statement.json` | 附录 C/F 的节点声明测试数据（**11 个签名字段**） |
| `statement_canon.bin` | `JCS(statement.json)` 规范化字节，360 字节 |
| `sig_input.bin` | `b"hivelink-node-statement-v0\n" + statement_canon.bin`，387 字节；SHA-256 = `0b21f89f094c3f989c3bd2d11957a4caabe8139dd8d64905f9e7e1e2b3032b2d` |
| `sig.der` | 用测试私钥对 `sig_input.bin` 签出的 ECDSA P-256 SHA-256 ASN.1 DER 签名（72 字节） |
| `testpub.der` / `testpub.pem` | 测试公钥（SPKI DER / PEM）；SPKI SHA-256 指纹 = `sha256:faa470e01a46b2d836fe7ef4f541b155560524a98cffbdebaaf171aedb17c489` |
| `testpub_b.der` | 另一把测试公钥，用于「换公钥验签失败」用例 |
| `testkey.pem` / `testkey_b.pem` | **仅测试用私钥**，只用于复算/生成向量 |
| `caps.json` | 附录 B 能力表示例 |
| `caps_canon.bin` | `JCS(caps.json)`，655 字节；去掉 `caps_digest` 后 SHA-256 = `sha256:accdfcd1b6b35f9a6f520318976f04d0434ab3eefcfbc0ccb1eca936e1f83260` |
| `make_vectors.py` | 生成向量的脚本（保留用于审计；其中 OpenSSL 路径是本机生成时的路径） |

## 安全声明

- `testkey.pem` / `testkey_b.pem` **只用于测试向量**；正式运行时 `hive` 不会加载它们，也不会把任何私钥写入日志、响应、广播或 `identity.json`。
- 不要把这组测试私钥用于任何真实节点。

## selftest 如何使用

`hive/selftest.py` 会检查：

1. `JCS(statement.json) == statement_canon.bin`（360B），`JCS(caps.json) == caps_canon.bin`（655B）；
2. 文档签名用 `testpub.der` 对 `sig_input.bin` 验签通过；去掉域标识、改字段、换公钥、换非白名单 `signature_alg` 均失败；
3. `caps_digest` 重算一致；
4. 配对 SAS 向量：对附录 F 的配对上下文计算 `SHA-256(JCS(ctx))` 前 8 位 hex → `49A0-1CB0`。

## 2026-12-17 勘误

参与签名的字段固定为 11 个：`origin_node_id / boot_id / counter / name / node_status / key_version / caps_schema_version / caps_revision / caps_digest / issued_at / expires_at`。`identity_public_key`、`signature_alg`、`signature` 是外层字段，**不参与签名**（运行时声明还会额外携带非签名的 `key_fingerprint` 供验签前自洽检查）。