## 统一记忆接入规范（`hakimi-memory`）

1. 若工作区投影了 `HAKIMI_EVERGREEN_DIGEST.md`，该文件由 DX4600 统一记忆中枢 `hakimi-memory` 单向生成，为**只读**常青备忘摘要，请勿手工编辑。
2. 回忆 BOISER 的项目、偏好或历史对话时，先用 `hakimi-memory` 的 `memory_recall`。查原话可设 `layers=["events"]`，再以命中轮次的 `event_id` 调用 `memory_read_conversation` 核对上下文，沿用用户指定的时间范围。摘录只作线索。查离散证据用 `memory_get_evidence`。仅当用户要求回顾整场会话时调用 `memory_review_conversation`，返回 `processing` 时按提示用同一 `event_id` 重试。
3. 完成深度调研、论文精读、定时巡检或重要任务交付后，调用 MCP 工具 `memory_record_experience`（设置 `source="hermes"`）将核心结论写回统一记忆中枢，使 Mac Antigravity 与 QQ/TG 分身立即可见。
4. 仅在 BOISER 明确要求保存新的长期偏好或约定时，调用 `memory_add_note` 写入常青备忘。
