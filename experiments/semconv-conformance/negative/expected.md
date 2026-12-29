| scenario | finding | level | ci |
|---|---|---|---:|
| invalid-content | `genai_content_schema` | violation | 2 |
| invalid-content | `genai_expected_attribute_missing` | violation | 11 |
| invalid-content | `instrumentation_scope_schema_url_missing` | violation | 2 |
| invalid-content | `missing_attribute` | violation | 230 |
| invalid-content | `not_stable` | improvement | 61 |
| invalid-content | `undefined_enum_variant` | information | 1 |
| invalid-content | span links received | | 2 |

### ci: findings other than missing_attribute, not_stable

- invalid-content: (resource or scope): `instrumentation_scope_schema_url_missing` ×2
- invalid-content: `chat claude-sonnet-4-5` (status error): `genai_expected_attribute_missing` `gen_ai.response.id` ×1
- invalid-content: `chat claude-sonnet-4-5` (status error): `genai_expected_attribute_missing` `gen_ai.response.model` ×1
- invalid-content: `chat claude-sonnet-4-5` (status error): `genai_expected_attribute_missing` `gen_ai.usage.input_tokens` ×1
- invalid-content: `chat claude-sonnet-4-5` (status error): `genai_expected_attribute_missing` `gen_ai.usage.output_tokens` ×1
- invalid-content: `chat claude-sonnet-4-5` (status error): `genai_expected_attribute_missing` `server.address` ×1
- invalid-content: `chat claude-sonnet-4-5` (status error): `undefined_enum_variant` `error.type` ×1
- invalid-content: `chat claude-sonnet-4-5` (status unset): `genai_expected_attribute_missing` `gen_ai.response.id` ×2
- invalid-content: `chat claude-sonnet-4-5` (status unset): `genai_expected_attribute_missing` `gen_ai.response.model` ×2
- invalid-content: `chat claude-sonnet-4-5` (status unset): `genai_expected_attribute_missing` `server.address` ×2
- invalid-content: `invoke_agent claude-code` (status unset): `genai_content_schema` ×2

### ci: 68 attribute keys outside the registry

`agent.errors`, `agent.llm_requests`, `agent.session_id`, `agent.strace.behavior.failed_operation_count`, `agent.strace.behavior.recovered_operation_count`, `agent.strace.behavior.retry_count`, `agent.strace.behavior.unresolved_failed_operation_count`, `agent.strace.cost.total_usd`, `agent.strace.depth`, `agent.strace.event.event_id`, `agent.strace.event.previous_hash`, `agent.strace.event.provenance`, `agent.strace.event.redacted`, `agent.strace.evidence.gap_codes`, `agent.strace.evidence.gap_count`, `agent.strace.evidence.gaps`, `agent.strace.evidence.schema_version`, `agent.strace.evidence.status`, `agent.strace.finish_reason`, `agent.strace.last_model_request_failed`, `agent.strace.link.type`, `agent.strace.parent_event_id`, `agent.strace.parent_session_id`, `agent.strace.provenance`, `agent.strace.provider`, `agent.strace.redacted`, `agent.strace.redacted_event_count`, `agent.strace.request.event_id`, `agent.strace.request.previous_hash`, `agent.strace.request.provenance`, `agent.strace.request.redacted`, `agent.strace.response.event_id`, `agent.strace.response.parent_event_id`, `agent.strace.response.previous_hash`, `agent.strace.response.provenance`, `agent.strace.response.redacted`, `agent.strace.session_status`, `agent.tool_calls`, `exception.escaped`, `gen_ai.completion`, `gen_ai.prompt`, `gen_ai.system`, `gen_ai.tool.input.auth_header`, `gen_ai.tool.input.command`, `gen_ai.tool.input.description`, `gen_ai.tool.input.path`, `gen_ai.tool.input.prompt`, `gen_ai.tool.input.subagent_type`, `gen_ai.tool.output`, `input.mime_type`, `input.value`, `llm.cost.total`, `llm.finish_reason`, `llm.invocation_parameters`, `llm.model_name`, `llm.provider`, `llm.token_count.completion`, `llm.token_count.prompt`, `llm.token_count.prompt_details.cache_read`, `llm.token_count.prompt_details.cache_write`, `llm.token_count.total`, `metadata`, `openinference.span.kind`, `output.mime_type`, `output.value`, `service.version`, `session.id`, `tool.name`
