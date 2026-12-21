# 宿主专属工具的静态 schema（由 shell-tool 原有 TOOLS 原样抽出，经 ToolRegistry.register 注入内核）
# 注意：parameters 内部的键顺序保持抽取前原样（tools 段字节敏感，影响前缀缓存）。
HOST_TOOL_SPECS = [{'name': 'ask_user',
  'description': '需要用户决定或补充信息时调用，返回用户的选择。单问题用 question+options，多问题用 questions 数组；选项的 next 可挂分支追问。',
  'parameters': {'type': 'object',
                 'properties': {'questions': {'type': 'array',
                                              'description': '问题数组（1~12 项，按顺序提问），与 '
                                                             'question/options 二选一',
                                              'items': {'type': 'object',
                                                        'properties': {'question': {'type': 'string',
                                                                                    'description': '问题文本'},
                                                                       'header': {'type': 'string',
                                                                                  'description': '可选短标签'},
                                                                       'options': {'type': 'array',
                                                                                   'description': '选项数组（1~20 '
                                                                                                  '项）；元素为字符串或 '
                                                                                                  '{label, '
                                                                                                  'value?, '
                                                                                                  'description?, '
                                                                                                  'next?}',
                                                                                   'items': {'anyOf': [{'type': 'string'},
                                                                                                       {'type': 'object',
                                                                                                        'properties': {'label': {'type': 'string',
                                                                                                                                 'description': '显示文本'},
                                                                                                                       'value': {'type': 'string',
                                                                                                                                 'description': '返回值（与 '
                                                                                                                                                'label '
                                                                                                                                                '不同时）'},
                                                                                                                       'description': {'type': 'string',
                                                                                                                                       'description': '补充说明'},
                                                                                                                       'next': {'type': 'array',
                                                                                                                                'description': '选中后追问的问题数组（同 '
                                                                                                                                               'questions '
                                                                                                                                               '元素，最多 '
                                                                                                                                               '4 '
                                                                                                                                               '层）',
                                                                                                                                'items': {'type': 'object'}}},
                                                                                                        'required': ['label']}]}},
                                                                       'default': {'type': 'integer',
                                                                                   'description': '默认项序号'}},
                                                        'required': ['options']}},
                                'question': {'type': 'string',
                                             'description': '单个问题的问题文本（与 options 搭配使用）'},
                                'options': {'type': 'array',
                                            'description': '选项数组（1~20 项）；元素为字符串或 {label, value?, '
                                                           'description?, next?}',
                                            'items': {'anyOf': [{'type': 'string'},
                                                                {'type': 'object',
                                                                 'properties': {'label': {'type': 'string',
                                                                                          'description': '显示文本'},
                                                                                'value': {'type': 'string',
                                                                                          'description': '返回值（与 '
                                                                                                         'label '
                                                                                                         '不同时）'},
                                                                                'description': {'type': 'string',
                                                                                                'description': '补充说明'},
                                                                                'next': {'type': 'array',
                                                                                         'description': '选中后追问的问题数组（同 '
                                                                                                        'questions '
                                                                                                        '元素，最多 '
                                                                                                        '4 '
                                                                                                        '层）',
                                                                                         'items': {'type': 'object'}}},
                                                                 'required': ['label']}]}},
                                'default': {'type': 'integer', 'description': '单问题默认项序号'},
                                'answers': {'type': 'array',
                                            'description': '直接答案数组（按提问顺序填序号/选项原文/自定义文本；分支未触发则跳过）',
                                            'items': {'type': 'string'}},
                                'answer': {'type': 'string',
                                           'description': '单问题直接答案（序号/选项原文/自定义文本）'}},
                 'required': []}},
 {'name': 'compress_context',
  'description': '上下文压缩（交接文档）：上下文过长或把工作交给后续时调用。摘要需包含已完成工作与关键决策、'
                 '关键结论/文件路径/约束与用户偏好、未完成或下一步（只指向最新 todo 快照块，不要复制待办正文）、'
                 '关键数据/示例/引用；若已有旧交接摘要（history 块），应合并仍为真的事实，不要丢弃。'
                 '保存摘要新版本并请求压缩当前上下文；下一轮（无论是否 -n）自动新开会话并注入 <history>。'
                 '待办留在 todo，不要复制进摘要；content 与 path 至少提供一个。',
  'parameters': {'type': 'object',
                 'properties': {'content': {'type': 'string',
                                            'description': '摘要正文（Markdown）：背景、已完成工作与关键决策、'
                                                           '关键结论/文件路径/约束与用户偏好、未完成或下一步'
                                                           '（只指向最新 todo 快照块，不要复制待办正文）、'
                                                           '关键数据/示例/引用；已有旧交接摘要（history 块）时'
                                                           '合并仍为真的事实'},
                                'path': {'type': 'string', 'description': '可选：本地文本文件，内容一并写入摘要'}},
                 'required': []}},
 {'name': 'work_state',
  'description': '工作状态：todo 是线程待办（未完成项跨会话继承），摘要记录已完成工作与背景。action：todo_list 查看；todo_add '
                 '增待办；todo_update 改内容/状态（需 base_version）；summary_get 查看摘要/版本（可分页）；summary_edit '
                 '局部替换或追加生成新版本（需 base_version；不传 old_text 则追加 new_text）。改摘要不压缩上下文，需要交接压缩用 '
                 'compress_context。<todo version=N> 是当时快照，以版本号最大的最新块为准。',
  'parameters': {'type': 'object',
                 'properties': {'action': {'type': 'string',
                                           'enum': ['todo_list',
                                                    'todo_add',
                                                    'todo_update',
                                                    'summary_get',
                                                    'summary_edit'],
                                           'description': '要执行的动作'},
                                'base_version': {'type': 'integer',
                                                 'description': '期望版本（修改时必填）；summary_get 时为要查看的版本'},
                                'items': {'type': 'array',
                                          'description': 'todo_add: [{content}]；todo_update: [{id, '
                                                         'content?, status?}]',
                                          'items': {'type': 'object',
                                                    'properties': {'id': {'type': 'string',
                                                                          'description': '短编号（如 '
                                                                                         '3/#3）'},
                                                                   'content': {'type': 'string',
                                                                               'description': '待办内容'},
                                                                   'status': {'type': 'string',
                                                                              'enum': ['pending',
                                                                                       'in_progress',
                                                                                       'done',
                                                                                       'cancelled'],
                                                                              'description': '待办状态'}}}},
                                'id': {'type': 'string', 'description': '单个 todo 短编号（如 3/#3）'},
                                'status': {'type': 'string',
                                           'enum': ['pending', 'in_progress', 'done', 'cancelled'],
                                           'description': 'todo 状态'},
                                'old_text': {'type': 'string',
                                             'description': 'summary_edit 要替换的旧片段（须唯一匹配）'},
                                'new_text': {'type': 'string',
                                             'description': '替换后的文本；无 old_text 时追加到末尾'},
                                'offset': {'type': 'integer',
                                           'description': 'summary_get 起始偏移（字符）'},
                                'max_chars': {'type': 'integer', 'description': '单页最大字符数'}},
                 'required': ['action']}}]
