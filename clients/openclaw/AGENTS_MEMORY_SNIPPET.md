## 统一记忆接入规范（`hakimi-memory`）

1. 工作区中的 `HAKIMI_EVERGREEN_DIGEST.md` 是由 DX4600 统一记忆中枢 `hakimi-memory` 单向投影生成的**只读**常青备忘摘要。**严禁编辑该文件，也不要在工作区另建 `MEMORY.md`。**
2. 需要回忆 BOISER 的过往项目、偏好或历史对话时，优先调用 MCP 工具 `memory_recall` 与 `memory_get_evidence`。
3. 完成深度调研、论文精读、定时巡检或重要任务交付后，调用 MCP 工具 `memory_record_experience`（设置 `source="openclaw"`）将核心结论写回统一记忆中枢，使 Mac Antigravity 与 QQ 分身立即可见。
4. 仅在 BOISER 明确要求保存新的长期偏好或约定时，调用 `memory_add_note` 写入常青备忘。
