# DLSS5 PLUS 上游依赖全自动 Gitee 镜像同步器

此目录用于配合 **GitHub Actions** 全自动同步 `REFramework-nightly` 和 `MFGAdaUnlock-RenoDx` 到独立 Gitee 镜像仓（默认 `https://gitee.com/pennyone/dlss5-upstream-mirror`），实现：

- **全自动零维护**：每 4 小时自动检查上游 GitHub Release，仅在 SHA-256 变化时下载、校验、切片并推送；
- **永不膨胀爆仓**：每次推送采用孤儿单提交（`orphan` + `force push`），Gitee 镜像仓永远恒定在 ~26 MB，绝不影响主仓 `dlss5-plus`（也不会与 `wuwa+` 冲突）；
- **避开 Gitee 10 MB 匿名下载限制**：自动按 7 MiB 切片为 `.part01` / `.part02` 并按内容哈希路径存放（避免 Gitee CDN 缓存错配）；
- **安全不降级**：客户端拼装后仍严格核对上游官方 SHA-256。

---

## 一次性配置步骤（配完后永久无需手动操作）

### 第 1 步：在 Gitee 新建独立公开空仓库
1. 登录 Gitee（`pennyone`），新建**公开仓库**：`dlss5-upstream-mirror`（不要勾选初始化 README，或者勾选也可以，首次同步会自动覆盖）。
2. 前往 Gitee「个人设置 → 私人令牌（Personal Access Tokens）→ 生成新令牌」：
   - 勾选权限：`projects`（仓库读写权限即可）。
   - 复制生成的 Token 备用。

### 第 2 步：在 GitHub 新建同步仓库（公开仓库免费不限 Actions 时长）
1. 在 GitHub 新建一个**公开仓库**（例如 `dlss5-upstream-sync`）。
2. 将本目录（`upstream-mirror-sync/`）里的全部文件（含 `.github/workflows/sync-upstream.yml`、`sync_upstream.py`、`upstream_targets.json`）提交推送到该 GitHub 仓库的默认分支。

### 第 3 步：在 GitHub 配置密钥并手动测试一次
1. 打开该 GitHub 仓库 → **Settings → Secrets and variables → Actions → New repository secret**：
   - Name：`GITEE_TOKEN`
   - Secret：粘贴第 1 步生成的 Gitee 私人令牌。
   - （如果你的 Gitee 用户名/仓库名不是 `pennyone` / `dlss5-upstream-mirror`，可在 `Variables` 里额外配置 `GITEE_OWNER`、`GITEE_USER`、`GITEE_REPO`，同时修改主仓 `update_manifest.json` 里的 `upstream_mirror_base_url` 即可，无需重编安装器。）
2. 进入 GitHub 仓库顶部 **Actions → Sync Upstream Dependencies to Gitee Mirror → Run workflow**，等待约 20 秒变绿即大功告成！
3. 打开 `https://gitee.com/pennyone/dlss5-upstream-mirror/raw/master/upstream_manifest.json`，能看到包含 `REFramework.zip` 和 `renodx-mfgunlock.addon64` 的 JSON 即生效。

> 以后无需任何手动操作：GitHub Actions 会每 4 小时自动巡检并更新镜像仓。如需修改备用公共镜像池，直接编辑 `upstream_targets.json` 中的 `fallback_mirrors` 即可全网热生效。
