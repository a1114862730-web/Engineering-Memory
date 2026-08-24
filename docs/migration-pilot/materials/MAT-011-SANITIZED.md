# PROJECT_REGISTRY_V1

版本：`EMH_PROJECT_REGISTRY_V1`。

可选的 `console/run/project-registry.json` 形态：

```json
{
  "registry_version": "EMH_PROJECT_REGISTRY_V1",
  "projects": {
    "project:example": {
      "title": "Example",
      "directories": ["<PROJECT_ROOT>"]
    }
  }
}
```

Registry 只提供显式目录映射与标题；Canonical ROOM 实体仍是 Room 权威，不能维护第二份 Room 真相。Receipt project 必须在 Canonical 中解析到 exactly one `ACTIVE + default_detail_search=true` PROJECT Room；零个或多个都 fail-closed。旧的无版本 `{project_id: entry}` 文件只读兼容，禁止自动注册项目或创建 Room。
