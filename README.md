<div align="center">

# 🛡️ AgentGuard

**The Runtime Safety Enclave & Zero-Latency Rollback Engine for Autonomous AI Coding Agents**  
**面向自主 AI 编程 Agent 的轻量级运行时安全守门人与无感快照回滚中枢**

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Linux-blue?logo=apple)](https://github.com/leeeway/AgentGuard)
[![Python](https://img.shields.io/badge/python-3.10%2B-brightgreen?logo=python)](https://python.org)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-orange.svg)](https://github.com/leeeway/AgentGuard/pulls)

*Works seamlessly with **Claude Code**, **OpenAI Codex**, **Google Antigravity**, **Cursor CLI**, **Aider**, and custom LLM Agent runtimes.*

</div>

---

## 当前实现状态（0.1.0）

当前为本地会话回滚 MVP，下面的产品特性与架构描述是目标设计，并非全部已实现。

- `agentguard init`：创建配置，重复运行不会覆盖已有配置。
- `agentguard run -- <command>`：按配置检查**启动命令**，保存执行前后快照，实际运行程序并传递退出码。
- `agentguard status`：列出最近未完全撤销会话的剩余变更，支持 `--json`。
- `agentguard history`：查看会话状态、退出码和变更路径数量，支持 `--json`。
- `agentguard diff`：查看最近一次会话的差异摘要，支持指定会话、路径和显式文本内容输出。
- `agentguard undo --dry-run`：预检快照和冲突，列出待恢复路径，不修改文件或会话状态。
- `agentguard undo` / `undo --all`：当前均撤销最近一次完整会话；再次执行可撤销更早的会话。若会话结束后相关文件又被修改，会拒绝整个撤销。

**保护边界：**当前不是安全沙箱，默认不拦截子进程；可选 Python/Node.js Hook 检查支持的进程启动事件；Python/Node.js 可另行启用受保护文件访问检查，不拦截网络访问，也没有凭据遮蔽功能。启动命令正则检查可以被绕过，不能用于运行不可信代码。会话期间请勿同时手动编辑工作区：快照无法区分同时发生的人为编辑和 Agent 编辑。后台进程必须在会话结束前退出。

新快照将文件清单存放于 `.agentguard/snapshots`，文件内容按 SHA-256 哈希去重存放于 `.agentguard/objects`；相同内容跨文件、跨会话共享一个对象。记录文件权限和符号链接，不跟随符号链接。旧版内嵌内容的快照仍可读取和撤销。跳过所有 `.git` 和 `.agentguard` 目录项；因此不恢复 Git 元数据，也不恢复指向工作区外的文件内容。包含未跟踪、被 Git 忽略的文件及密钥文件，快照未加密，请将 `.agentguard/` 保持在 Git 忽略列表中。默认每次快照都读取范围内的全部文件。大型工作区可用 `run --incremental` 减少同一会话内的重复读取。

执行前快照失败会阻止启动；异常中断留下的不完整会话不能自动撤销。并发运行、撤销和清理通过内核锁互斥；包装器被强制终止后，直接执行的 Agent 或验证进程只要仍持有继承的锁描述符，就会继续阻止重入。锁释放后，新版遗留标记可在下一次操作时自动接管；旧格式或损坏标记需人工确认。读取和回滚前会校验快照标识、路径、父目录结构、文件类型、权限与 Base64 内容；拒绝符号链接形式的快照目录和记录文件。快照临时文件会在替换前 flush/fsync。校验用于发现结构损坏，不提供签名或防篡改保证。回滚会预检冲突，但不是文件系统原子事务，磁盘故障或同时写入仍可能造成部分恢复。

### 当前支持的配置

初始化默认使用 `dangerous_commands = "block"`，支持 `block`、`ask`、`warn`，`blocked_patterns` 为 Python 正则列表。`snapshots.max_history` 默认为 30，保留最近的普通会话；固定及待处理恢复会话另外保留。`privacy.protected_files` 用于显式启用的 Python/Node.js 文件保护。下文的 mask_mode 和 auto_snapshot 选项属于规划，当前不生效；当前始终创建会话快照。

### 可复用运行 Profile

在 `.agentguard/config.toml` 添加命名配置：

```toml
[profiles.python_ci]
python_hooks = true
protect_files = true
rollback_on_failure = true
verify = ["python -m unittest discover -s tests"]
verify_timeout = 120
verify_checkpoint = true

[profiles.node_dev]
node_hooks = true
protect_files = true
```

```bash
agentguard profiles                 # 查看配置名称和能力摘要
agentguard profiles --json
agentguard run --profile python_ci -- python agent_worker.py
agentguard run --profile node_dev -- node agent_worker.js
# 仅本次保留失败改动
agentguard run --profile python_ci --no-rollback-on-failure -- python agent_worker.py
# 保留验证，仅本次跳过检查点
agentguard run --profile python_ci --no-verify-checkpoint -- python agent_worker.py
# 仅本次跳过验证、超时和检查点
agentguard run --profile python_ci --no-verify -- python agent_worker.py
```

Profile 只有显式通过 `--profile` 选择才生效，不保存或替换主 Agent 命令。名称支持字母、数字、下划线和连字符，首位须为字母或数字。布尔键包括 `python_hooks`、`node_hooks`、`protect_files`、`rollback_on_failure` 和 `verify_checkpoint`。`verify` 是命令字符串数组，`verify_timeout` 是有限正数秒数。未知键、类型错误和无效命令引号会在读取配置时报告。profile 不改变 safety、privacy 或 snapshots 的工作区策略。

显式命令行选项优先于 Profile，Profile 优先于内置默认值。布尔选项可用对应的 `--no-…` 参数关闭。命令行提供 `--verify` 时会替换 Profile 的整组验证命令，省略时沿用 Profile。超时和检查点只有存在生效的验证命令时才可启用。`--no-verify` 关闭本次验证及其超时和检查点，不能与显式的 `--verify`、`--verify-timeout` 或 `--verify-checkpoint` 同用。文件保护需要至少一种 Hook。

验证命令在运行前与启动命令一起检查，profile 不绕过确认或阻断。verify 中不隐式执行 shell 展开。`profiles` 列表只显示能力、验证数量和超时，不显示验证命令参数；`history` 保存选用名称和实际生效选项的元数据，不复制验证命令文本。配置在启动时读取，执行过程中修改它不会改变本次已解析的验证或防护选项。请将 profile 配置视为可执行配置，只使用已审阅的验证命令。

### 按文件撤销

```bash
agentguard undo --path src/main.py --dry-run
agentguard undo --path src/main.py --path tests/test_main.py
agentguard undo   # 继续撤销该会话剩余改动
```

`--path` 精确匹配工作区相对路径，可重复使用，不展开 glob；作用于最近一个尚未完全撤销的会话，不能与 `--all` 同时使用。所有选定路径在写入前一起检查，任一冲突或无效选择都会拒绝本次撤销。未选中文件上的后续编辑不会阻止本次恢复。

当前支持常规文件和符号链接的新增、修改、删除；目录本身、涉及目录的类型转换，以及需要重建缺失父目录的恢复必须使用完整 `undo`。部分恢复会记入 restored_paths，历史状态为 partially-undone，并显示 remaining_paths；`status` 隐藏已恢复路径，`diff` 仍保留完整原始差异。后续完整撤销跳过已恢复路径，因此其后的人工编辑会保留；若这些文件妨碍恢复目录结构，则仍拒绝撤销。所有剩余变更恢复后才将会话标记为 undone。

`agentguard status --json` 返回保留会话数量 `session_count`、最近未完全撤销会话的 `session.id` 和 `session.state`，以及剩余的 `changes`。变更沿用 `diff --json` 的路径、类型和权限元数据。全部会话已撤销或没有历史时，`session` 为 `null`。会话缺少结束快照时，`state` 为 `incomplete`，`changes` 为空。结果来自已保存的快照；检查当前工作区的变化可用 `drift`。

### 补录中断会话的结束快照

如果包装器中断，或命令执行后未能保存结束快照，`undo` 会停在这个不完整会话。等 Agent 和验证进程退出后，可以先预览，再把当前工作区补录为结束快照。

```bash
agentguard recover --dry-run
agentguard recover --session <预览中的会话ID>
agentguard undo --dry-run
agentguard undo
```

`recover` 只处理最新且尚未撤销的会话，`--session` 可校验目标 ID 与预览一致。补录沿用原会话的路径排除规则和当前容量限制。它保存当前文件状态，随后由 `undo` 检查冲突并执行回滚。请先检查预览中的路径，因为中断后到补录前的人工编辑也会计入差异。补录时间记录在 `history --json` 的 `recovered_at`，原命令的退出状态和验证结果以已有记录为准。结束快照超出预算时，可调整预算后重试。

自动化可用 `recover --dry-run --json` 获取会话 ID、匹配范围内的差异和 `fingerprint`。保存时传入 `recover --session "$SESSION_ID" --expect-fingerprint "$FINGERPRINT"`，会在持锁读取后核对文件内容、权限和符号链接等快照状态。指纹不匹配时会拒绝保存，并保留不完整会话供重新预览。预览分块计算文件哈希，排除路径上的变化不影响指纹。正式补录也支持 `--json`。

### 撤销后的重做

```bash
agentguard redo --dry-run                # 预览本次会重做的路径
agentguard redo                          # 恢复最近撤销会话的已撤销结果
agentguard redo --path src/main.py        # 仅重做指定文件，可重复 --path
agentguard redo --session <完整会话ID>    # 显式选择保留会话
```

redo 从会话执行后快照恢复文件，不重新运行 Agent、验证命令或 Shell。默认选择最近发生撤销且仍有已撤销路径的会话，连续完整 undo 后可按相反顺序 redo；无撤销时间信息的旧会话按会话 ID 从早到晚作为后备。指定 --session 可选择其他会话，但仍需通过冲突检查，不提供强制覆盖。

完整 redo 恢复该会话**全部尚未重做的已撤销路径**，不只代表最近一次 --path 操作；--path 精确选择文件或符号链接，目录结构变化和缺失父目录需完整 redo。多路径一起预检，任一冲突会拒绝整次操作。其他文件的人工编辑不会被改动；若它们影响目录移除或父目录结构，则仍会阻止重做。preview 不改文件及恢复状态，仍需取得工作区锁。

部分 redo 后历史继续显示 partially-undone，剩余已撤销路径可继续 redo，也可 undo 撤销已重新应用的部分。history --json 的 redo_paths 列出可重做路径，redo_count 记录成功重做次数；status 随当前恢复状态更新，diff 保留原始执行差异。重做不会改写原命令退出码、验证结果或自动回滚事件，CLI 成功退出仅表示文件重新应用成功。

自动回滚的结果也可重做，以便检查失败产物。固定状态、快照排除范围、权限和符号链接继续沿用原会话。快照损坏、不完整会话或后续编辑导致的冲突会拒绝操作；重做与撤销一样不是文件系统原子事务。历史裁剪后无法重做该会话，需长期保留时先 pin。原始运行审计日志不会因重做而新增命令执行记录。

### 撤销与重做的 JSON 预览

```bash
agentguard undo --dry-run --json
agentguard undo --session "$SESSION_ID" --expect-fingerprint "$UNDO_FINGERPRINT" --json
agentguard redo --dry-run --json --path src/main.py
agentguard redo --session "$SESSION_ID" --path src/main.py --expect-fingerprint "$REDO_FINGERPRINT"
```

`undo --session` 要求当前最新且尚未完全撤销的会话与指定 ID 一致。预览之后即使有新会话完成，执行时也会在工作区锁内重新校验目标和文件冲突。按路径预览后，执行时请传入相同的 `--path`。

`undo` 和 `redo` 的 JSON 包含 `operation`、`session`、`dry_run`、`paths` 和 `conflicts`。工作区冲突会返回退出码 1 和非空的 `conflicts`，整批操作会被拒绝。没有可操作会话时，默认选择返回 `session: null` 与空路径数组。无效选择、会话不匹配及读取失败等错误通过标准错误输出。

有可操作会话且预览通过时，`--dry-run --json` 还会返回 `fingerprint`。执行时传入该值可核对操作、目标会话、路径选择和已撤销状态。若指纹已过期，命令会在改动文件前退出并提示重新预览。即使指纹匹配，执行仍会重新检查工作区冲突。

预览和执行只检查与本次恢复相关的工作区路径及其父目录。待删除目录会额外检查直接子项。后续加入的子目录会以目录路径报告冲突，目录内的文件无需逐个读取。

撤销和重做先通过清单选择会话，然后读取并校验目标会话的全部内容对象。显式指定 `redo --session` 时可直接读取对应清单。其他会话的对象丢失或损坏时，目标会话仍可恢复。需要诊断整个历史时可使用 `agentguard doctor`。

### 修改后自动验证

```bash
agentguard run --rollback-on-failure \
  --verify 'python -m unittest discover -s tests' \
  --verify 'python -m compileall -q src' \
  -- python agent_worker.py
```

`--verify` 可重复指定：主命令成功后按顺序执行，首个非零退出就停止后续验证。主命令失败则跳过所有验证。验证使用同一工作目录和启用的 Python/Node.js Hook 环境，全部目标命令在主命令启动前完成规则检查。格式错误、空命令或被阻断的验证命令会阻止整个会话启动。

验证参数按 shell 引号规则拆分，但不隐式启动 shell，不进行管道、重定向、变量或通配符展开；需要这些功能时显式使用 `sh -c '...'`。验证程序无法启动时视为退出 127。不要把不可信输入拼入验证命令。

最终退出码来自主命令或首个失败的验证命令。默认保留失败改动；配合 `--rollback-on-failure` 时，验证失败会触发整个会话回滚，包括验证产生的文件。结束快照在所有已执行验证结束后保存，因此 `diff` 记录 Agent 与验证流程的合计改动。自动恢复的限制同下文。

`history --json` 增加 `command_exit_code`（主命令退出码）和 `verification`（请求次数、已执行退出码、状态）。状态为 disabled、pending、skipped、passed 或 failed。不保存验证命令参数，验证程序自身的终端输出不做遮蔽。

### 验证前检查点与逐条回滚

通过 `--verify-checkpoint` 或 Profile 的 `verify_checkpoint = true` 启用。Agent 成功退出后，在每条验证命令启动前保存独立快照。最后一条执行的命令共用会话结束快照。未启用检查点时，仍只记录整个会话的起止状态。

例如，下面的第一条验证命令格式化源码，第二条运行测试。想保留格式化结果、只撤销测试产生的文件时，执行一次 `undo --step`。

```bash
agentguard run --verify-checkpoint --incremental \
  --verify 'python format.py' --verify 'python -m pytest' -- python edit.py
agentguard diff --phase verification-2
agentguard undo --step --dry-run --json
agentguard undo --step                    # 回到格式化之后、测试之前
agentguard status --json
agentguard redo --step                    # 恢复测试后的文件状态
```

连续使用 `undo --step` 从后往前依次撤销每条验证命令，最后撤销 Agent 的改动。`redo --step` 按原顺序恢复文件，不重新运行命令。即使相邻快照内容相同，也会移动一步。停在任一检查点时，普通 `undo` 直接退到会话开始，普通 `redo` 直接前进到会话结束。

### 查找单条验证命令的改动

编号从 1 开始。`--phase agent` 查看 Agent 改动，`--phase verification` 查看全部验证的净改动，`--phase verification-N` 只比较第 N 条验证前后的快照。默认 `diff` 仍展示完整会话的原始差异。

```bash
agentguard history --phase verification-2 --under src
agentguard diff --phase verification-1 --contents --path src/main.py
agentguard show --snapshot after-verification-1 -- src/main.py
agentguard export --snapshot after-verification-1 --dry-run --json
```

`before-verification` 是第一条验证之前的快照。`after-verification-N` 指第 N 条命令结束时的快照，最后一条对应 `after`。这些名称也可用于 `compare`、`drift` 和 `verify-export`。`history --json` 的 `checkpoints` 按顺序列出起止快照之间的检查点，`active_checkpoint` 表示当前停留的检查点，未停留时为 `null`。

### 恢复保护与兼容性

- `--step` 沿用会话选择、工作区锁、内容校验和冲突预检，可配合 `--session`、`--dry-run`、`--json` 和 `--expect-fingerprint`。JSON 中的 `from_snapshot`、`to_snapshot` 标明移动方向。指纹覆盖起止快照、完整检查点序列及当前操作。若待恢复路径有后续编辑，整步会被拒绝。
- `--step` 与 `--path`、`--all` 互斥。按文件部分恢复的会话需要先完成撤销或重做。停在检查点时也不能单独恢复某个路径。
- `history --state at-checkpoint` 列出停在检查点的会话，这些会话受历史裁剪保护。`status` 和 `remaining_paths` 反映从会话开始到当前检查点的净改动，`redo_paths` 对应从当前检查点到会话结束的净改动。
- 主命令失败时跳过验证。验证失败或超时时保留该条命令的结果，后续命令不生成检查点。启用 `--rollback-on-failure` 仍会自动撤销整个会话，之后可以逐步重做。
- 检查点保存失败会阻止下一条命令启动，保留已保存的快照，可用 `recover` 补录结束状态。没有检查点、缺少结束快照或已经补录的会话不能分步恢复。补录后仍能查看两端都有独立快照的验证改动，补录的结束状态不会归到某一条命令。
- 多个检查点使用 version 6 清单，旧客户端无法读取。仅有一个检查点的会话沿用 version 3 或 4，停在该检查点时使用 version 5。旧会话若只记录了整个验证阶段，仍按整个阶段撤销和重做。每增加一条验证命令会多一次快照扫描，大型工作区可配合 `--incremental` 减少重复读取。

### 验证超时控制

```bash
agentguard run --rollback-on-failure \
  --verify-timeout 120 \
  --verify 'python -m unittest discover -s tests' \
  -- python agent_worker.py
```

`--verify-timeout` 接受有限的正数秒数，可带小数，必须与 `--verify` 一起使用。它分别限制每项验证的执行时间，不限制主 Agent 命令、快照或回滚时间；默认不设置超时。

启用后，验证在独立会话中运行，stdin 为 EOF，stdout/stderr 沿用终端，适合非交互测试和构建。超时向验证进程组发送 SIGTERM，等待主验证进程退出（最多 1 秒），再发送 SIGKILL 清理仍在同组的后代进程，等待主验证进程回收后才记录结束快照。后续验证停止，最终退出码为 124；配合 `--rollback-on-failure` 可自动恢复改动。

历史 verification 元数据增加 `timeout_seconds` 与 `timed_out`（从 1 开始的超时验证编号）。这可区分真实超时与程序自行返回 124。自行创建新会话或进程组的后代可逃离清理范围；验证命令应等待自身子进程退出，不应启动脱离进程组的后台任务。此机制适用于 macOS/Linux。

### 执行前检查与规则解释

```bash
agentguard check -- rm -rf build
agentguard check --json -- git push --force origin main
```

`check` 使用与 `run` 相同的启动命令评估逻辑，不执行目标命令、不创建快照、不写入历史，也不会弹出确认。输出决策、配置模式、所有命中的规则编号和总规则数；编号对应 `blocked_patterns` 数组，从 1 开始。不会回显命令参数或规则内容。

退出码：0 表示 allowed 或 warning（通过 JSON 的 decision 区分）；3 表示 blocked；4 表示 confirmation-required；1 表示配置或读取错误；2 表示 CLI 用法错误。CI 可据此决定是否继续。`ask` 的检查结果不会替用户批准实际运行。

它只预测启动命令检查，不模拟 shell 展开、子进程或文件访问，allowed 不代表安全证明。空规则列表显示 rule_count=0；缺失 `blocked_patterns` 也视为空列表，不隐式恢复默认规则。配置中的 safety/snapshots 必须是 TOML 表，规则必须是字符串数组，正则必须有效，max_history 必须是正整数。配置验证失败时拒绝启动命令。

### 失败自动恢复（可选）

```bash
agentguard run --rollback-on-failure -- python agent_worker.py
# 包装“修改 + 验证”流程；任一阶段失败就撤销该会话
agentguard run --rollback-on-failure -- sh -c 'python edit.py && python -m unittest discover -s tests'
```

默认失败后保留改动，方便排查。显式启用后，命令非零退出（包括被信号终止）会在保存结束快照后恢复本次会话；成功退出则保留改动。恢复成功仍返回命令原始退出码，信号退出转换为 shell 状态（例如 SIGTERM 为 143），因此 CI 不会把失败误判为成功。恢复后的历史标记为 undone，`diff` 仍展示失败执行前后的差异。

恢复复用快照完整性与冲突检查。若冲突或 I/O 错误导致恢复失败，CLI 返回 1，并在错误信息及历史中保留原命令退出码。此时先检查工作区，再决定是否执行 `undo`；恢复不是原子事务。自动恢复只作用于已捕获的工作区文件，不恢复 Git 元数据、网络请求或外部文件。

不要在会话期间手动编辑工作区，否则这些编辑也可能被撤销。后台子进程必须随主命令结束。无法启动程序、没有完整结束快照、AgentGuard 自身被强制终止或 Ctrl-C 中断包装器时，不承诺自动恢复。`history --json` 的 `automatic_rollback` 字段记录 disabled、pending、not-started、not-needed、restored 或 failed；pending 表示没有确认恢复完成，需要人工检查。

### Python 子进程命令检查（可选）

```bash
agentguard run --python-hooks -- python agent_worker.py
```

通过 `PYTHONPATH` 注入 `sitecustomize`，安装 CPython audit hook，检查 `subprocess.Popen`、`os.system`、`os.exec`、`os.posix_spawn` 和 `os.spawn` 事件。规则沿用 `[safety]` 配置。默认继承环境的 Python 子进程也会加载 Hook；`warn` 放行并输出规则编号，`block` 拒绝，`ask` 在子进程中按拒绝处理，不读取 Agent 的 stdin。诊断不输出命令参数，以免泄露参数中的凭据。

这是协作式防误操作机制。`python -I/-E/-S`、清除环境、其他语言进程、原生扩展和未覆盖的系统调用可能绕过它；不会监控 shell 内部执行的每条命令。注入会优先加载 AgentGuard 的 `sitecustomize`，现有同名启动模块不会自动串联，依赖此模块的环境请勿启用。Node.js 使用下述独立开关启用。

### Python 受保护文件打开拦截（可选）

```bash
agentguard run --python-hooks --protect-files -- python agent_worker.py
```

`--protect-files` 必须配合至少一种运行时 Hook；此处使用 `--python-hooks` 阻止命中规则的 Python 文件打开操作，包括读取、写入和读写模式。适用于触发 CPython `open` 审计事件的 `open`、`io.open`、`pathlib` 和普通 `os.open` 路径访问。命中后抛出 `PermissionError`，不读取或替换文件内容，独立于危险命令的 block/ask/warn 模式；若程序未处理异常而失败，可配合 `--rollback-on-failure` 恢复会话。

配置示例（在已有 privacy 表中修改，不要重复建表）：

```toml
[privacy]
protected_files = [
    ".env*", "**/.env*", "*.pem", "*.key",
    "~/.ssh", "~/.aws/credentials", "~/.config/gcloud"
]
```

这是缺省规则；显式配置会替换默认列表。启用保护时规则不能为空。相对 glob 针对启动时的工作区，支持 `*`、`?`、`[]`，其中 `*` 可跨路径分隔符。绝对路径及 `~/` 相对受保护 Python 进程的家目录匹配；目录命中时，其后代也受保护。规则区分大小写，不支持环境变量插值。检查命名路径和解析后的符号链接目标，切换工作目录不改变原工作区范围。继承 Hook 环境的 Python 子进程和验证命令沿用策略。

`audit` 中的 `file.open` 只记录阻断事件，rules 指向 protected_files 的 1-based 编号，而不是 blocked_patterns；不记录被访问路径或内容。`history --json` 的 file_protection 表示是否启用了此功能。正常文件打开不逐条记录，避免审计日志膨胀。

保护只在 Hook 安装后生效，不覆盖 Python 启动早期读取、预先打开的文件描述符、原生扩展直接系统调用、dir_fd 相对访问、硬链接别名、路径替换竞态或其他语言/Shell 进程，也不拦截 unlink/rename。`-I/-E/-S` 或清除环境仍可绕过。未实现凭据伪装、网络过滤或输出遮蔽。该机制依据 [CPython open 审计事件](https://docs.python.org/3/library/audit_events.html)；[Python 文档](https://docs.python.org/3/library/sys.html#sys.addaudithook) 明确将 Python 级 audit hooks 定位为可被绕过的机制。

文件打开保护与快照排除是两套独立策略：包装器仍会快照工作区中的密钥文件，内容未加密；若不希望保存，应同时配置 snapshots.exclude，但被排除文件将无法回滚。被保护规则命中的脚本或依赖也会被拒绝打开，请缩小过宽的规则。

### Node.js 子进程命令检查（可选）

```bash
agentguard run --node-hooks -- node agent_worker.js
# 同时启用两个运行时，适合跨语言子进程
agentguard run --python-hooks --node-hooks -- node agent_worker.js
```

通过 `NODE_OPTIONS=--require=...` 加载 Hook，保留已有的 `NODE_OPTIONS`。检查 `child_process` 的 `spawn`、`spawnSync`、`exec`、`execSync`、`execFile`、`execFileSync` 和 `fork`，支持 CommonJS、ESM 和 `util.promisify(exec/execFile)`。继承环境的 Node.js 子进程会继续加载检查。命中规则时同步抛出带 `code = "AGENTGUARD_BLOCKED"` 的错误；Promise 包装会拒绝。`warn` 放行，`ask` 按拒绝处理。

Node.js 使用 JavaScript 正则，Python 使用 Python 正则。同一份 `blocked_patterns` 必须兼容启用的运行时；例如 Python 的 `(?i)` 不能用于 Node.js。不兼容的正则会导致 Node.js 启动失败。Hook 检查命令和参数，不检查环境变量或 shell 展开后的内容。应用可替换 Hook、清除环境或直接调用原生接口绕过检查，因此不适用于隔离不可信代码。已有的 Node.js preload 也可能改变其行为。

### Node.js 受保护文件访问检查（可选）

```bash
agentguard run --node-hooks --protect-files -- node agent_worker.js
# Python 与 Node.js 相互启动时，分别启用两种 Hook
agentguard run --python-hooks --node-hooks --protect-files -- node agent_worker.js
```

沿用 `privacy.protected_files`，与 Python 一样默认关闭、命中即拒绝，不受 dangerous_commands 的 warn/ask 模式影响。glob 从同一份配置转换，支持 `*`、`?`、`[]`，包括否定字符集和 Unicode；`~/` 在受保护 Node.js 进程中展开。相对路径以会话工作区为范围，切换目录后仍生效；检查符号链接目标，并为尚不存在的文件解析已有父目录。

覆盖 [Node.js fs API](https://nodejs.org/api/fs.html) 中以下路径接口：

- 同步：openSync、readFileSync、writeFileSync、appendFileSync。
- 回调：open、readFile、writeFile、appendFile；拒绝通过异步回调返回，不同步抛出策略错误（未传回调时除外），支持 util.promisify。
- Promise：fs.promises / node:fs/promises 的 open、readFile、writeFile、appendFile；拒绝时 Promise reject。
- 流：createReadStream、createWriteStream；受保护路径在创建流之前**同步抛错**，调用方需 try/catch。

支持字符串、UTF-8 Buffer 和 file URL 路径。策略错误 code 为 AGENTGUARD_PROTECTED_FILE，不含文件路径或内容。正常路径沿用原接口返回值。通过 [syncBuiltinESMExports](https://nodejs.org/api/module.html#modulesyncbuiltinesmexports) 同步 ESM 绑定。审计中的 fs.* 事件仅记录阻断，规则编号对应 protected_files，source 为 node；后续 Python/Node.js 子进程及验证命令在继承环境时继续应用各自的 Hook。

这是可被绕过的应用层检查，不覆盖模块加载器内部读取、openAsBlob、copyFile/cp、unlink/rename、预先打开的 fd/FileHandle、直接 new ReadStream/WriteStream、原生扩展、Shell 或清除 Hook 环境的进程。硬链接、大小写别名和检查后替换路径也不能提供系统级隔离。快照仍独立保存文件内容；保护规则不等于快照排除或凭据遮蔽。

### 会话历史与差异审计

```bash
agentguard history                  # 最近 20 次会话，最新优先
agentguard history --json --limit 5  # 机器可读元数据
agentguard history --failed --profile ci --limit 5
agentguard history --state incomplete --state partially-undone
agentguard history --json --path src/main.py --under tests --limit 5
agentguard history --phase verification --under dist
agentguard diff                      # 最近一次会话，包括已撤销会话
agentguard diff --session <完整会话ID>
agentguard diff --contents --path src/main.py
agentguard diff --json --path src/main.py
agentguard diff --under src --path pyproject.toml --exit-code
```

历史记录包括会话 ID、状态（complete / incomplete / partially-undone / at-checkpoint / undone）、UTC 开始与结束时间、退出码、启用的 Hook 和变更路径数量。旧快照缺少的元数据显示为空；没有成功取得进程退出状态时，退出码显示 unknown。只记录会话元数据，不保存启动命令参数。普通历史随 `max_history` 裁剪，固定及待处理恢复会话不计入该数量。

`history --failed` 仅匹配已记录的非零退出码，包括验证失败及随后已撤销的会话。`--state` 和 `--profile` 可以重复指定，同一选项匹配任一值，不同选项的条件需同时满足。Profile 名称按历史记录精确匹配，删除或重命名当前配置中的 Profile 后仍可查询原名称。这些选项可与路径和阶段筛选组合，`--limit` 在所有筛选完成后生效。

历史筛选支持可重复的精确路径 `--path` 和目录范围 `--under`，命中任一范围就会纳入结果。默认按整个会话的净差异筛选，`--phase agent` 或 `--phase verification` 则查看对应阶段。仅显式指定阶段时，列出该阶段有变更的会话。筛选沿用 `diff --phase` 的快照要求，跳过该阶段不可比较的会话。结果包含已撤销的会话，`--limit` 在筛选后生效。JSON 的 `matched_phase` 和 `matched_paths` 给出匹配阶段和路径。

`diff` 比较保存的执行前后快照，不读取当前工作区内容。默认只显示新增、删除、修改路径；`--contents` 读取并校验选中变更的文件内容，再显示 UTF-8 文本 unified diff、权限和符号链接目标。正文可能包含凭据。二进制内容省略，终端控制字符转义。`--path` 可重复，按工作区相对路径精确匹配。不完整会话没有最终差异；`--session` 使用完整会话 ID，不支持前缀匹配。运行时决策日志见下文“会话决策审计”，不覆盖 shell 内部每条命令。

`history`、`status`、路径级 `diff` 和裁剪预览根据快照清单判断变更，并检查引用的文件对象是否存在。需要验证全部对象的内容哈希时，运行 `agentguard doctor`。旧版内嵌式快照继续从清单读取。

`diff --json` 返回会话 ID `session`、比较阶段 `phase` 和按路径排序的 `changes` 数组。每条变更包含 `path`、`change`（added、deleted 或 modified）、`before` 和 `after`。前后两侧记录文件类型与适用的权限位，缺失侧为 `null`。无变更时数组为空，指定的 `--path` 在所选阶段无变更时会报错。显式添加 `--contents` 可查看符号链接目标和转义后的文本差异 `patch`，二进制文件的 `patch` 为 `null`。

`diff` 和 `compare` 都支持可重复的 `--under`，查看指定目录本身及其后代的变更。它可以与 `--path` 组合，命中任一范围就会纳入结果，重叠路径只报告一次。目录范围没有变更时返回空结果。添加 `--exit-code` 后，有匹配差异返回 3，无差异返回 0，读取或检查失败返回 1。

### 跨会话比较快照

```bash
agentguard compare "$FIRST_SESSION_ID" "$SECOND_SESSION_ID" --json
agentguard compare "$FIRST_SESSION_ID" "$SECOND_SESSION_ID" --under src --exit-code
agentguard compare "$FIRST_SESSION_ID" "$SECOND_SESSION_ID" \
  --from-snapshot before-verification --to-snapshot before --path src/main.py --contents
```

`compare` 接受两个完整会话 ID，默认比较两次会话的结束快照。两侧均可选 `before`、`before-verification`、`after-verification-N` 或 `after`。默认只读取快照清单，添加 `--contents` 后才读取并校验所选变更的内容对象。旧格式内嵌文件与新版对象按内容和权限比较。

JSON 的 `from` 和 `to` 标明各自的会话、快照阶段和排除规则，`changes` 沿用 `diff` 的结构。新增与删除表示路径在其中一份清单中出现。两次会话采用不同的排除规则时，请结合各自的记录范围解读。

### 检查工作区与快照的差异

```bash
agentguard drift --json --exit-code
agentguard drift --under src --under tests --path pyproject.toml --exit-code
agentguard drift --snapshot before --path src/main.py --contents
```

`drift` 默认将当前工作区与最新会话的结束快照比较。可用 `--session` 指定完整会话 ID，并用 `--snapshot` 选择 `before`、`before-verification`、`after-verification-N` 或 `after`。比较沿用该会话的排除规则和当前配置的快照容量预算。`--path` 检查精确路径，`--under` 检查目录本身及其后代。两种选项都可重复或组合使用，重叠范围只检查一次。

比较期间持有工作区锁。默认以最多 1 MiB 的读取块计算当前文件的内容哈希。显式传入 `--contents` 可查看正文差异，此模式会保留当前文件内容。JSON 返回会话 ID、快照阶段、会话排除规则和 `changes`。加上 `--exit-code` 后，有差异返回 3，无差异返回 0，读取或检查失败返回 1。

### 从快照提取单个文件

```bash
agentguard show --snapshot before -- src/main.py > /tmp/main.before.py
agentguard show --snapshot before-verification -- dist/result.bin > /tmp/result.bin
agentguard show --session <完整会话ID> -- src/main.py
```

`show` 默认从最新会话的结束快照提取文件，可指定完整会话 ID 和快照阶段。路径必须精确匹配快照中的相对路径，且对应常规文件。输出是原始字节，保留二进制内容和换行。命令只读取所选会话及文件，通过校验后才输出，适合工作区已有后续编辑或该会话已撤销的情况。中断会话中已保存的起始快照和验证前检查点同样可用。

### 导出快照归档

```bash
agentguard export /tmp/agentguard-session.tar
agentguard export /tmp/agentguard-src.tar --snapshot before-verification --under src
agentguard export /tmp/agentguard-src.tar.gz --gzip --under src
agentguard export --dry-run --json --under src --path pyproject.toml
agentguard export /tmp/agentguard-review.tar --under src --path pyproject.toml
agentguard export /tmp/agentguard-review.tar --under src --path pyproject.toml \
  --expect-fingerprint "$EXPORT_FINGERPRINT"
```

`export` 默认导出最新会话的结束快照。可通过 `--session` 指定完整会话 ID，通过 `--snapshot` 选择 `before`、`before-verification`、`after-verification-N` 或 `after`。可重复用 `--under` 选择快照内的目录，归档同时保留其父目录和相对路径。

`--path` 选择精确路径，可与 `--under` 组合，重叠条目只导出一次。`--dry-run` 可省略目标路径，预览归档条目和未压缩的文件总字节数。预览从清单和对象元数据统计大小，正式导出时才读取并校验新版对象正文。`--json` 在预览和正式导出时都可返回会话、条目和大小。

`export --dry-run --json` 返回 `fingerprint`。传入 `--expect-fingerprint` 后，正式导出会在持锁状态下核对会话、快照阶段、选中条目的快照记录以及压缩方式。计划变化时，命令会在创建归档前退出并提示重新预览。预览后可再填写目标路径，也可以用预览给出的会话 ID 指定原会话。

tar 保留快照内的文件内容、空目录、普通权限位和符号链接。命令在校验文件内容并完成归档后才发布仅所有者可读写的目标文件，拒绝覆盖已有路径。目标目录需要支持硬链接。导出从快照读取，适合在其他目录检查会话结果。

`--gzip` 生成压缩的 tar 归档。新版快照对象会分块读入，写入归档的同时校验 SHA-256。旧快照的内嵌文件仍从清单解码。

### 核对导出的归档

```bash
agentguard verify-export /tmp/agentguard-src.tar.gz --session "$SESSION_ID" --under src --json
```

`verify-export` 自动识别 tar 和 tar.gz，并按 `export` 的会话、阶段和范围参数核对归档。它分块检查文件 SHA-256，并核对普通权限位、空目录、符号链接目标及归档结束标记。缺失、额外或重复条目也会报告。校验使用保留的快照清单，不解压到磁盘。

校验通过时返回 0，归档可读但与快照不符时返回 3，读取失败或归档损坏时返回 1。`--json` 提供 `matches`、条目数量和按路径标明的问题。

### 快照排除规则

在现有 `[snapshots]` 配置表中添加：

```toml
exclude = ["node_modules", "dist", "**/node_modules", "*.log"]
```

使用工作区相对路径、正斜杠和区分大小写的 glob 匹配。采用 Python `fnmatchcase` 语义：`*` 可以匹配路径分隔符，`**` 没有独立的 Git ignore 语义；例如 `*.log` 匹配任意层级的日志文件。根目录的 node_modules 用 `node_modules`，嵌套目录用 `**/node_modules`。目录本身匹配时，整个子树不再扫描；末尾不要加 `/`。不支持否定规则，不自动使用 `.gitignore`。

排除的文件不读取内容、不进入差异审计、不计入容量预算，也无法通过普通或自动回滚恢复。不要排除需要保护的源码。`snapshot-plan --json` 显示生效的 exclude，`history --json` 的 snapshot_excludes 记录会话范围。执行结束快照与撤销沿用会话开始时的规则，不受后来配置变化影响；没有该字段的旧会话按原来的完整范围恢复。

如果 Agent 创建的目录内存在被排除或其他未记录的内容，撤销删除该目录会在预检阶段报冲突，避免部分恢复或误删。排除规则属于快照范围控制，不阻止 Agent 读取或修改对应路径。

### 会话内增量快照扫描

适合大量文件中每次只修改少数文件的项目。可按次开启，也可以在现有 `[snapshots]` 表中加入 `incremental = true`。命令行选项优先，默认关闭。

```bash
agentguard run --incremental -- python edit.py
agentguard run --incremental --verify-checkpoint --verify "python -m pytest" -- python edit.py
agentguard history --limit 1 --json
agentguard run --no-incremental -- python edit.py
```

每次 `run` 都完整读取初始工作区。验证前检查点和结束快照仍遍历目录，按路径与上一阶段比较设备、inode、模式、大小、修改时间和状态变更时间。仅当这些信息一致、位于清单所在文件系统且状态变更时间早于上一份清单写入时间时，才复用文件对象。索引只保存在本次运行的内存中。新增或变化的普通文件逐个读取完整内容，读取期间发现大小或元数据变化会停止保存。目录和符号链接每次重新记录。

各阶段都保存完整清单，并在发布前逐个校验所有引用对象的 SHA-256，同一对象每阶段只校验一次。被复用文件仍计入容量预算。扫描中断可能留下未引用的对象，可用 `gc --dry-run` 检查。撤销、重做、补录和工作区差异检查仍独立读取所需内容。

`history --json` 中的 `incremental_scans` 按 `before`、`before_verification`、`after_verification_N`、`after` 列出已完成的增量扫描。每项包含实际读取的工作区文件数和字节数（`read_files`、`read_bytes`），以及复用的文件数和字节数（`reused_files`、`reused_bytes`）。统计不含对象校验读取量。普通会话返回空对象。

增量模式依赖文件系统可靠更新元数据。若存储系统会缓存或保留全部上述属性，内容变化可能被漏记，建议使用 `--no-incremental`。请避免其他进程并发改写工作区。大量文件同时变化、对象校验或磁盘同步占主导时，提速幅度可能有限。

### 大文件块级增量快照

`agentguard run --incremental -- python edit.py` 默认将 **超过 1 MiB** 的普通文件按固定的 1 MiB 分块，末块保留原始长度。相同内容共用 SHA-256 对象，包括同一文件的重复块、不同文件、检查点和历史会话间的相同块。较小的文件沿用整文件对象。未启用增量扫描时保持原有存储方式。

对于内容不同的 64 个块组成的 64 MiB 文件，若只覆盖一个字节，下一份快照通常只新增一个 1 MiB 对象和清单记录。发生变化的文件仍会完整读一遍，逐块计算哈希，同时计算整文件 SHA-256。文件开头插入或删除字节可能使后续块全部错位。第一次分块需要创建和同步更多对象，可能增加首次快照耗时。

如需在使用增量扫描的同时继续写整文件对象，可在现有 `[snapshots]` 表中设置 `block_dedup = false`。此设置只影响新会话。已有整文件对象不会自动拆分，已有分块会话也不会因撤销、重做或固定而改存整文件。

快照清单保存块的顺序、文件长度、整文件哈希及这些字段的校验值。保存前校验物理对象，重组和导出时还会校验整文件哈希。导出按块流式写入，撤销和重做仍需在内存中还原目标会话内容。`storage --json` 可对比逻辑文件大小和去重后的实际对象字节数。容量预算始终按文件完整大小计算。

### 快照容量预检与预算

```bash
agentguard snapshot-plan
agentguard snapshot-plan --json
```

只扫描文件元数据，统计常规文件、目录、符号链接、文件总字节数和最大文件；不读取文件内容，不创建快照。与实际快照一致，跳过 `.git` / `.agentguard`，不跟随符号链接。退出码 0 表示当前清单未发现超限或不支持的文件类型，3 表示发现问题。它不是读取权限验证，也不保证后续文件不发生变化。

可在已有配置的 `[snapshots]` 表中添加（单位为字节）：

```toml
max_file_bytes = 52428800    # 单文件 50 MiB
max_total_bytes = 524288000 # 单次完整清单 500 MiB
```

两项均为可选正整数，未设置即不限制，旧配置行为不变。总量按所有文件的逻辑大小累计，去重文件也计入；不是磁盘占用或 Python 内存上限。实际读取采用有界读取并再次检查长度，以发现扫描后增长的文件。

执行前超限会阻止命令启动。执行后超限会报错并留下不完整会话，保留执行前快照和当前工作区。调整预算后，可先用 `recover --dry-run` 预览补录。已保存会话的撤销不套用后来设置的预算，以免阻断已有恢复数据。

### 关键会话保留与历史裁剪

```bash
agentguard pin                       # 固定最新保留会话
agentguard pin --session <完整会话ID>
agentguard unpin --session <完整会话ID>
agentguard prune --dry-run           # 预览超出 max_history 的普通会话
agentguard prune --dry-run --json    # 包括受保护会话及保留原因
agentguard prune --expect-fingerprint "$PRUNE_FINGERPRINT"
agentguard prune                     # 删除候选会话清单
agentguard gc --dry-run              # 再检查可释放的内容对象
```

运行结束后的自动裁剪和 `prune` 使用相同策略。`snapshots.max_history` 限制未受保护的普通会话数量（按会话 ID 从旧到新排序），额外保留 pinned、incomplete、at-checkpoint、尚未完全撤销的部分恢复会话，以及 automatic_rollback 为 pending/failed 且尚未完全撤销的会话。已完全撤销的失败恢复会话重新参与普通裁剪。实际保留总数因此可能超过 max_history。

`pin/unpin` 默认选择最新保留会话，可使用完整 ID 指定，也可对已撤销会话固定以便审计。取消固定不会立即清理，下一次运行或显式 prune 才会裁剪；它也不会解除 incomplete、部分恢复或未完成自动恢复的保护。`history --json` 增加 pinned 和 retention_reasons，文本历史显示 pinned 状态。旧记录默认未固定。

`prune --dry-run --json` 返回 `fingerprint`。可将该值传给 `prune --expect-fingerprint`，执行时持锁重新计算并核对保留上限、候选会话、保留会话及其保护原因。如果计划变化，命令会在删除会话清单前退出，并提示重新预览。计划匹配后仍会校验快照内容。

有裁剪候选时，`prune` 在删除前校验所有清单引用的内容，每个不同的对象分块读取一次。发现损坏时停止删除。多份清单的删除不是原子事务，删除阶段的 I/O 错误可能导致部分裁剪。操作与运行、撤销、GC 共用工作区锁；预览也需取得锁，但不删除会话或改动源码。它不自动删除内容对象或审计日志；后续 gc 只释放已无保留会话引用的对象。固定并不绕过撤销冲突检查，也不提供跳过中间会话直接覆盖工作区的能力。升级前的版本不认识这些保留标志，请勿用旧版裁剪需要保留的会话。

### 快照空间回收

```bash
agentguard storage        # 查看快照清单、保留对象和可回收对象的大小
agentguard storage --json
agentguard gc --dry-run   # 预览无引用对象数量与可释放字节数
agentguard gc --dry-run --json
agentguard gc --expect-fingerprint "$GC_FINGERPRINT"
agentguard gc             # 删除无引用内容对象
```

`storage` 统计当前保留的快照和对象，并与 GC 共用引用规则，包括旧快照和验证前检查点。JSON 的 `snapshots.logical_file_bytes` 累计每份快照中的文件大小，重复引用也计入。`total_bytes` 汇总清单和对象的文件字节数，排除审计日志、临时文件及文件系统分配开销。`objects.reclaimable` 给出当前无引用对象的数量和大小。

统计期间持有工作区锁。新版快照的对象大小取自文件元数据，旧版快照从清单计算内嵌文件大小。报告会检查引用对象是否存在。可用 `gc --dry-run` 核验哈希并确认回收范围。

`gc --dry-run --json` 返回每个候选对象的 ID 和字节数、合计字节数以及 `fingerprint`。执行时传入 `--expect-fingerprint`，会在持锁状态下重新验证快照引用并核对候选清单。如果对象 ID 或大小有变化，命令会在删除前退出并提示重新预览。正式回收也可通过 `--json` 输出已处理的对象和数量。

`snapshots.max_history` 裁剪会话清单后，内容对象保留至显式执行 `gc`。垃圾回收与运行、撤销共用工作区锁，先读取并校验所有保留会话，再删除不被引用的对象。已撤销会话仍可用于差异审计，因此它们引用的内容会保留。存在损坏清单、丢失对象或哈希不匹配时停止清理，不自动修复或丢弃历史。

多检查点会话使用 version 6。其他会话停在检查点时使用 version 5，含分块文件时使用 version 4，只引用整文件对象时按是否含检查点使用 version 3 或 2。当前版本兼容旧清单，不会批量迁移历史。旧版 AgentGuard 无法读取 version 4，请先升级共用此工作区的客户端，再启用分块。请保护 `.agentguard/` 的访问权限，内容对象以明文保存。

### 会话决策审计

```bash
agentguard audit                      # 最新保留会话的最后 100 个事件
agentguard audit --json --limit 20
agentguard audit --session <完整会话ID>
agentguard audit --decision blocked --decision warning --limit 20
agentguard audit --source cli --event verification.1 --json
agentguard audit --all-sessions --decision blocked --limit 20 --json
```

新会话在 `.agentguard/audit/<会话ID>.jsonl` 记录启动检查、实际执行的验证启动，以及启用 Python/Node.js Hook 时的子进程检查事件；启用文件保护后还记录 Python/Node.js 受保护文件访问的阻断事件。每行包含 UTC 时间、PID、来源、事件名、决策和规则编号，不接受或保存命令参数、规则文本、文件内容。CLI 记录所有命中规则，运行时 Hook 记录首个命中规则；无命中记录 allowed。ask 经用户批准的 CLI 启动记录 confirmed，子进程 ask 仍按 blocked 处理。

`audit` 先按 `--source`、`--event`（精确事件名）和 `--decision` 筛选，再按追加顺序输出最后 N 条匹配记录。同一选项重复指定时匹配任一值，同时使用不同选项时须满足每个选项。`--json` 返回数组，没有匹配事件或旧会话没有日志时返回空数组。

`--all-sessions` 搜索全部仍保存的审计日志，包括快照已经裁剪的会话。结果按会话 ID 从旧到新排列，同一会话内按追加顺序排列。`--limit` 对所有匹配事件生效，每条结果包含 `session` 字段。读取损坏日志时会报告会话 ID 和行号。此选项与 `--session` 互斥。

可通过完整 ID 查询已被 max_history 裁剪的会话日志；审计日志单独保留，不会被 gc 或快照裁剪直接删除；可按下文使用 audit-prune 或显式启用自动日志保留策略。文本输出转义终端控制字符。日志文件初始权限为 0600，拒绝符号链接日志路径；日志写入失败会阻止对应的受检查启动，不静默丢弃事件。

这是协作式决策记录，不是不可篡改日志；应用可以清除环境或绕过 Hook，日志也可能在崩溃时损坏，读取时会报告问题。它记录检查结果，不代表命令已经执行成功，不覆盖 shell 内部的每条命令。新会话启动前被规则拒绝或用户取消的操作尚不保存为会话日志。Node.js 内部调用可能产生多条事件。文件内容、程序终端输出和其他未启用 Hook 的进程不在审计范围内。

### 审计日志保留与清理

```bash
agentguard audit-prune --dry-run --json  # 预览日志数量和可释放字节
agentguard audit-prune --expect-fingerprint "$AUDIT_PRUNE_FINGERPRINT"
agentguard audit-prune --keep 30         # 额外保留最新 30 份归档日志
agentguard audit-prune --keep 0          # 仅保留仍有关联快照的会话日志
```

“归档日志”指会话快照清单已不再保留的日志。清理始终保留**全部仍有关联快照的日志**，包括普通、固定、未完成和恢复失败会话；keep 只限制额外归档日志数量，按会话 ID 先后排序，不限制总字节数。显式命令未传 --keep 时，采用下述配置；未配置则默认 30。JSON 输出包含候选日志、字节数、快照关联日志和额外保留归档日志。

`audit-prune --dry-run --json` 返回 `fingerprint`。正式执行时使用相同的 `--keep` 设置，并传入 `--expect-fingerprint`，即可在持锁状态下核对保留数量、日志的会话归属和大小。计划变化时，命令会在删除前退出并提示重新预览。

可选自动策略：

```toml
[audit]
max_archived_sessions = 30
```

接受非负整数，0 表示不额外保留归档日志。不设置此项时不自动删除日志，兼容旧行为；设置后，在运行结束并完成快照历史裁剪后按此策略清理。手动 --keep 仅覆盖本次命令，不修改配置。自动清理失败会明确报错，已完成命令的退出状态仍保存在 history 中。

日志清理共用工作区内核锁，预览也需取得锁。检查所有受管日志为普通文件，有候选时在删除前分块校验保留快照引用的内容。发现损坏快照、符号链接或异常日志存储路径时停止删除。仅处理标准会话 ID 命名的 .jsonl，其他文件保留且只报告数量。规划与清理不读取日志正文，也不验证其 JSON 内容；已损坏且符合归档条件的旧日志仍可能被清除。它不改源码、快照或内容对象，文件逐个删除不构成原子事务，删除阶段 I/O 错误可能造成部分清理。需要长期审计的日志应先保留其会话快照（例如 pin），或另行备份。

### 异常中断后的工作区锁恢复

运行、撤销、重做、固定会话、快照/审计裁剪和 gc 使用 macOS/Linux 的 [fcntl.flock](https://docs.python.org/3/library/fcntl.html#fcntl.flock) 非阻塞排他锁。`.agentguard/workspace.lock` 是持久的内核锁载体，操作结束后继续保留；**不要删除它来解锁**，否则可能产生不同锁文件 inode 并失去互斥。`.agentguard/session.lock` 是当前操作的版本化标记，正常结束时移除。

包装器把锁描述符传给直接启动的 Agent 和验证进程，因此包装器被 SIGKILL 后，这些进程仍在运行并保留描述符时，其他修改工作区历史的操作仍会被拒绝。它们退出且所有锁描述符释放后，下一次操作拿到内核排他锁，才会自动替换可识别的遗留 session.lock。正常异常退出也会释放持有的描述符。

`doctor --json` 的 workspace-lock 检查带 state：

- idle：内核锁空闲，没有遗留标记。
- active：有操作或保留描述符的进程正在持锁，应等待其结束。
- recoverable：内核锁空闲，存在可识别的新版遗留标记；下一次 run/undo/gc 可接管。
- legacy：标记为旧版、损坏或缺少原内核锁载体，无法确认所有权。仅在确认所有旧会话及子进程停止后，人工处理 session.lock。

诊断只探测已有锁，不创建或删除锁文件。锁恢复不等于恢复文件改动：异常中断留下的 incomplete 会话仍需单独检查。该机制依赖进程保留锁描述符和文件系统的 flock 语义；主动关闭描述符、未继承描述符的后台后代进程、删除/替换锁载体或不提供兼容 flock 的共享文件系统不在保证范围内。Agent 仍需等待自己的后台任务结束，不应混用不兼容的旧版包装器。

### 工作区故障诊断

```bash
agentguard doctor
agentguard doctor --json
agentguard doctor --session "$SESSION_ID" --json
agentguard doctor --audit                      # 同时检查全部受管日志，包括归档日志
agentguard doctor --audit --session "$SESSION_ID" --json
```

集中检查配置、空规则集、工作区锁、快照存储路径、每个会话清单及其引用内容的哈希完整性，并提示不完整会话和未确认完成的自动恢复。某个快照损坏不会阻止检查其他快照。JSON 输出包含稳定的问题 code、级别、会话标识和建议处理动作，便于 CI 或外部界面集成。

传入一个或多个 `--session`（完整会话 ID），可只检查指定会话的清单和引用对象。配置、工作区锁和存储目录检查仍会执行。找不到指定会话时报告 `snapshot-not-found`，并继续检查其他指定会话。省略 `--session` 时检查全部保留会话。

新版快照引用的内容对象按最多 1 MiB 的读取块进行校验。同一对象即使被多个会话或检查点引用，每次 `doctor` 也只校验一次。每个受影响会话的 `snapshot-integrity` 错误在 `object_issues` 中列出所有缺失、不可读或校验失败的对象，各条包含对象 ID、错误原因，以及 `references` 中的快照阶段 `snapshot` 和文件路径 `path`。文本模式也显示受影响的阶段和路径。旧版内嵌式快照仍按原格式校验。

默认不读取审计日志。加上 `--audit` 后，诊断会按 `audit` 查询使用的规则逐行检查事件格式，遇到坏行仍继续检查后续记录和其他日志。可在清理归档日志前运行一次。每份可读日志的 `audit-integrity` 结果包含有效事件数 `valid_events`、无效事件数 `invalid_events` 和首个错误行号 `first_invalid_line`（从 1 开始，无错误时为 `null`）。报告不回显事件内容。损坏、不可读或非普通文件的日志各记一个错误，日志目录异常报告 `audit-storage`。

`--audit` 配合 `--session` 时只检查指定会话的日志和快照。旧会话缺少日志时会显示 `audit-inventory` 提示，不计为错误。显式指定已裁剪的会话时，仍会报告 `snapshot-not-found`。日志格式检查无法发现被删除的记录或证明事件真实可信。

退出码 0 表示检查通过，1 表示存在错误，3 表示仅有警告。诊断不写文件、不删除锁、不自动恢复、不输出文件内容；哈希验证需要读取已保存的内容对象。只验证保留会话引用的对象，不检查所有孤立对象。对于新版内核锁可区分 active / recoverable，旧格式标记仍不能确定活动状态；运行中的工作区可能在检查期间变化。通过诊断不代表子进程防护已启用，也不是安全隔离证明。

### 开发验证

```bash
python -m unittest discover -s tests -v
python -m benchmarks.snapshot_scan --files 1024 --kib 64 --changed 10 --rounds 3
python -m benchmarks.block_snapshots --mib 64 --edits 5
```

`snapshot_scan` 在临时目录预热对象存储，交替运行完整和增量扫描，核对起止快照内容一致后报告耗时中位数。计时包括扫描、对象校验和清单保存，排除模拟修改、命令执行及历史裁剪。

`block_snapshots` 用两个独立的空对象库对比增量扫描下的整文件和分块存储。每次会话在同一个文件中覆盖一个字节。脚本核对每份快照的整文件摘要和最后一次重组的内容，报告首次快照、结束快照中位耗时、所有快照总耗时，以及清单和对象合计字节数。

---

## ⚡ Why AgentGuard? / 为什么需要 AgentGuard？

随着自主 AI Agent（如 Claude Code, Codex CLI, Aider, Antigravity）具备了终端执行命令与修改文件的能力，开发者日常正面临两难的困境：

1. **“信任困境”与被打断的心流**：
   - 每次命令都手动确认？一分钟弹窗几十次，彻底失去自主 Agent 的效率优势；
   - 开启全局自动执行（Auto-approve / YOLO mode）？随时面临误删目录（`rm -rf`）、误改生产配置、覆写关键分支或执行危险 Bash 脚本的灾难。
2. **灾难发生后无法秒级自愈**：
   - 当 Agent 修改了 10 几个文件后运行测试失败并开始“胡言乱语”，传统的 `git checkout` 或 `git reset` 会连带把开发者自己未提交的代码一并冲掉。
3. **敏感凭据被 Agent 当成上下文偷运**：
   - Agent 会不假思索地读取 `.env`、`~/.aws/credentials`、`id_rsa` 或内网 token，并原样打包成 Prompt 上传至第三方大模型服务商。

**AgentGuard** 专为解决这一终极痛点而生：采用 **100% 本地化（Local-First）、零网络劫持、零侵入代理** 的运行时防御机制，在提供极速命令校验、敏感凭据拦截的同时，提供 **微秒级无感 Git 快照**。只要 Agent 乱改，敲一下 `agentguard undo` 即可一键恢复，给开发者绝对的安全感。

---

## 🚀 Key Features / 核心特性

- **⏮️ 步级无损快照与秒级撤销 (Instant Undo & Time-Travel Snapshots)**
  - Agent 在执行写入/删除或每轮任务前，自动在本地 `.agentguard/snapshots` 记录文件系统差异快照。
  - **不干扰你的正常 Git Commit 历史**：即使你本地有正在编写但未 `git commit` 的改动，AgentGuard 依然能精准仅回滚 Agent 造成的变动。
  - 支持 `agentguard undo`（撤销最后一步）、`agentguard undo --all`（撤销本轮 Agent 的全部变更）。
- **🛑 破坏性命令本地防御网 (Destructive Command Firewall)**
  - 拦截高危级命令（如未隔离的 `rm -rf`、覆盖系统关键目录、重置主分支 `git push -f`、`mkfs`、改写系统 hosts 等）。
  - 支持 **Interactive Canary（金丝雀询问）** 与 **Auto-Block（静默阻断并回传给 Agent 提示错误）**。
- **🤫 敏感信息假体注入 (Canary / Honeypot Masking)**
  - 监控并拦截 Agent 对 `.env`、`*.pem`、`~/.ssh/`、`~/.config/gcloud` 的盲目读取。
  - 支持动态注入 Mock 占位符（Fake Credential），防止开发者个人密钥泄露至公有大模型云端。
- **🔌 无侵入包装与透明代理 (Universal Transparent Wrapper)**
  - 零配置适配任何 CLI 工具：只需在命令前加 `agentguard run -- <your-agent>`，例如：
    ```bash
    agentguard run -- claude
    agentguard run -- codex
    agentguard run -- aider
    ```
- **📊 差异审计与可视化日志 (Audit & Diff Inspector)**
  - 实时记录 Agent 执行的每一条 Shell 命令、受影响的文件清单与 Diff 差异，一目了然。

---

## 🏗️ Architecture / 架构设计

```mermaid
flowchart TD
    subgraph User["开发者交互层"]
        CLI["Terminal / Shell Session"]
    end

    subgraph AgentGuardCore["🛡️ AgentGuard 运行时安全核心"]
        Interceptor["Transparent Command & Subprocess Interceptor"]
        RulesEngine["Safety Rules Engine (Destructive Command Checker)"]
        Masker["Credential Masker & HoneyPot Injector"]
        SnapEngine["Git Worktree / Lightweight Snapshot Engine"]
    end

    subgraph Agents["自主 AI Agent (无感知兼容)"]
        CC["Claude Code"]
        CX["Codex CLI"]
        AD["Aider / Custom Agent"]
    end

    subgraph Workspace["本地项目工作区 (Protected Workspace)"]
        Code[".git & Project Source Files"]
        Secret[".env & Secrets (Protected)"]
        SnapStore[".agentguard/snapshots (Local-Only)"]
    end

    CLI --> Interceptor
    Interceptor --> RulesEngine
    RulesEngine -->|Pass & Snapshot| SnapEngine
    RulesEngine -->|Dangerous| CLI
    SnapEngine --> SnapStore
    Interceptor --> Masker
    Masker --> Agents
    Agents --> Code
```

---

## 📦 Quick Start / 快速开始

### 1. 安装 (Installation)

```bash
# 从源码安装开发模式
git clone https://github.com/leeeway/AgentGuard.git
cd AgentGuard
pip install -e .
```

### 2. 初始化项目防护 (Initialize)

在任意代码仓库根目录运行：

```bash
agentguard init
```
这会在当前目录生成轻量级的防护配置 `.agentguard/config.toml`。

### 3. 在受防护的环境中启动 Agent

无需更改你的 AI Agent 配置，直接通过 `agentguard run` 包装启动：

```bash
# 启动 Claude Code
agentguard run -- claude

# 或启动 Aider
agentguard run -- aider

# 或启动自定义开发脚本
agentguard run -- python agent_worker.py
```

### 4. 出现意外？一键撤回 (Instant Rollback)

当 Agent 把代码改崩了，或者执行了非预期的文件操作：

```bash
# 查看 Agent 刚才修改了哪些文件
agentguard status

# 先预览恢复路径并检查冲突
agentguard undo --dry-run

# 撤销最近一次完整会话
agentguard undo

# 撤销本次 Agent 会话以来的所有改动
agentguard undo --all
```

---

## ⚙️ Configuration / 配置说明 (`.agentguard/config.toml`)

```toml
[safety]
# 拦截级别: "block" (直接拒绝), "ask" (提示确认), "warn" (仅报警记录)
dangerous_commands = "ask"

# 高危命令拦截黑名单规则 (支持正则)
blocked_patterns = [
    "^rm\\s+(-[a-zA-Z]*r[a-zA-Z]*f|--recursive\\s+--force)",
    "^git\\s+push\\s+.*(-f|--force)",
    "^git\\s+reset\\s+--hard",
    ">\\s*/etc/",
    "mkfs",
    "dd\\s+if="
]

[privacy]
# 保护以下敏感路径，禁止 Agent 直接上传或读取
protected_files = [
    ".env*",
    "**/*.pem",
    "**/*.key",
    "~/.ssh/*"
]
# 当 Agent 读取被保护文件时：block (拒绝) | mask (注入占位虚构变量)
mask_mode = "mask"

[snapshots]
# 自动在危险变更前创建快照
auto_snapshot = true
# 保留最近快照数量
max_history = 30
```

---

## 🔒 Security Principles / 安全设计哲学

1. **100% Local-First & 零外网通信**：AgentGuard 没有任何云端服务，不收集任何日志或 Telemetry，纯本地运行。
2. **零网络劫持 / 零 CA 证书侵入**：区别于传统网络代理抓包工具，AgentGuard 采用系统底层进程包装与只读文件快照，绝不碰 TLS / CA 根证书，杜绝中间人泄露风险。
3. **非破坏性快照存储**：所有快照数据独立存储在 `.agentguard/` 本地目录，严禁影响开发者原有的正常 Git 提交历史与分支树。

---

## 🗺️ Roadmap / 路线图

- [x] CLI 骨架与核心规则拦截引擎
- [x] 执行前规则解释、JSON 决策输出与配置类型校验
- [x] 会话级完整快照与带冲突检查的 `agentguard undo` 回滚
- [x] 回滚预览、快照结构校验和只读目录恢复
- [x] 中断会话结束快照补录、预览与冲突检查
- [x] JSON 补录预览与工作区指纹校验
- [x] 按文件/符号链接撤销、部分恢复状态与剩余变更跟踪
- [x] 快照重做、按文件重做、预览与混合恢复状态冲突检查
- [x] 撤销与重做的 JSON 预览及撤销会话 ID 校验
- [x] 撤销与重做执行前校验预览指纹
- [x] 按恢复路径检查工作区冲突并保护待删除目录中的额外内容
- [x] 撤销和重做按目标会话加载并校验快照对象
- [x] 可选失败自动恢复，保留退出码与失败差异审计
- [x] 顺序验证命令、失败停止及验证失败自动恢复
- [x] 验证前检查点与 Agent、验证阶段的差异查询
- [x] 可复用检查点配置与分阶段 JSON 差异报告
- [x] 命名运行 Profile、显式命令行覆盖与能力查询
- [x] 验证超时、进程组清理和超时审计
- [x] 会话历史、JSON 元数据与按路径查看文本差异
- [x] JSON 状态查询与最新会话的剩余变更
- [x] 按文件、目录和执行阶段检索会话历史
- [x] 按状态、Profile 和失败结果筛选会话历史
- [x] 基于清单的历史查询、按需读取差异正文与去重校验
- [x] 跨会话和阶段比较保存的快照
- [x] 快照差异与跨会话比较的目录筛选和 CI 差异退出码
- [x] 工作区与快照比较、按路径检查和 CI 差异退出码
- [x] 按目录检查工作区差异并分块计算文件哈希
- [x] 从指定会话和阶段提取单个文件的原始字节
- [x] 导出整份快照或选定子树为 tar 归档
- [x] gzip 归档及快照对象流式导出校验
- [x] 归档预览、按精确路径导出和 JSON 清单
- [x] 导出归档前校验预览指纹
- [x] 将 tar 或 gzip 归档与原会话快照核对
- [x] 会话决策审计日志、Python/Node.js Hook 事件与 JSON 查询
- [x] 按来源、事件名和决策筛选会话审计日志
- [x] 跨会话筛选审计事件并查询保留的归档日志
- [x] 审计归档日志保留策略、清理预览与快照关联保护
- [x] 审计归档清理执行前校验预览指纹
- [ ] 更广泛进程事件覆盖
- [x] 内容寻址去重存储、旧快照兼容与垃圾回收预览
- [x] 垃圾回收 JSON 清单与执行前预览指纹校验
- [x] 快照存储统计、逻辑文件大小与可回收字节数
- [x] 会话固定、恢复数据保护与历史裁剪预览
- [x] 历史裁剪执行前校验预览指纹
- [x] 快照容量预检、单文件及总量预算
- [x] 快照排除规则、会话范围保存及撤销冲突保护
- [x] 只读健康诊断、多快照完整性报告和处理建议
- [x] 按会话选择诊断范围
- [x] 分块校验共享快照对象并报告所有受影响会话
- [x] 诊断问题对象对应的快照阶段与文件路径
- [x] 可选审计日志诊断，按会话报告损坏事件数量与首个错误行号
- [x] 内核工作区互斥锁、直接子进程持锁与中断标记自动接管
- [x] 会话内增量快照扫描、复用统计与可复现性能基准
- [x] 固定大小分块、跨会话块去重、流式归档和块级增量基准
- [x] 按 Agent 和验证阶段逐步撤销与重做
- [x] 多条验证命令间的独立检查点、按编号查看差异和逐条回滚
- [x] 可选 Python/Node.js 子进程 Hook 注入器（协作式命令检查）
- [x] Python 受保护文件打开拦截、自定义路径规则和无内容审计
- [x] Node.js 常用 fs 接口防护、异步/ESM 兼容与审计
- [ ] 凭据遮蔽与更广泛文件操作覆盖
- [ ] macOS 顶部状态栏轻量监控指示灯（显示当前 Agent 危险等级）
- [ ] 集成 VS Code / Cursor 侧边栏一键 Undo 插件

---

## 📄 License

This project is licensed under the [MIT License](LICENSE).
