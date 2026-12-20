# 宿主专属工具的静态 schema（由 shell-tool 原有 TOOLS 原样抽出，经 ToolRegistry.register 注入内核）
HOST_TOOL_SPECS = [{'description': '需要用户决定或补充信息时调用，返回用户的选择。单问题用 question+options，多问题用 questions 数组；选项的 next 可挂分支追问。',
  'name': 'ask_user',
  'parameters': {'properties': {'answer': {'description': '单问题直接答案（序号/选项原文/自定义文本）',
                                           'type': 'string'},
                                'answers': {'description': '直接答案数组（按提问顺序填序号/选项原文/自定义文本；分支未触发则跳过）',
                                            'items': {'type': 'string'},
                                            'type': 'array'},
                                'default': {'description': '单问题默认项序号', 'type': 'integer'},
                                'options': {'description': '选项数组（1~20 项）；元素为字符串或 {label, value?, '
                                                           'description?, next?}',
                                            'items': {'anyOf': [{'type': 'string'},
                                                                {'properties': {'description': {'description': '补充说明',
                                                                                                'type': 'string'},
                                                                                'label': {'description': '显示文本',
                                                                                          'type': 'string'},
                                                                                'next': {'description': '选中后追问的问题数组（同 '
                                                                                                        'questions '
                                                                                                        '元素，最多 '
                                                                                                        '4 '
                                                                                                        '层）',
                                                                                         'items': {'type': 'object'},
                                                                                         'type': 'array'},
                                                                                'value': {'description': '返回值（与 '
                                                                                                         'label '
                                                                                                         '不同时）',
                                                                                          'type': 'string'}},
                                                                 'required': ['label'],
                                                                 'type': 'object'}]},
                                            'type': 'array'},
                                'question': {'description': '单个问题的问题文本（与 options 搭配使用）',
                                             'type': 'string'},
                                'questions': {'description': '问题数组（1~12 项，按顺序提问），与 '
                                                             'question/options 二选一',
                                              'items': {'properties': {'default': {'description': '默认项序号',
                                                                                   'type': 'integer'},
                                                                       'header': {'description': '可选短标签',
                                                                                  'type': 'string'},
                                                                       'options': {'description': '选项数组（1~20 '
                                                                                                  '项）；元素为字符串或 '
                                                                                                  '{label, '
                                                                                                  'value?, '
                                                                                                  'description?, '
                                                                                                  'next?}',
                                                                                   'items': {'anyOf': [{'type': 'string'},
                                                                                                       {'properties': {'description': {'description': '补充说明',
                                                                                                                                       'type': 'string'},
                                                                                                                       'label': {'description': '显示文本',
                                                                                                                                 'type': 'string'},
                                                                                                                       'next': {'description': '选中后追问的问题数组（同 '
                                                                                                                                               'questions '
                                                                                                                                               '元素，最多 '
                                                                                                                                               '4 '
                                                                                                                                               '层）',
                                                                                                                                'items': {'type': 'object'},
                                                                                                                                'type': 'array'},
                                                                                                                       'value': {'description': '返回值（与 '
                                                                                                                                                'label '
                                                                                                                                                '不同时）',
                                                                                                                                 'type': 'string'}},
                                                                                                        'required': ['label'],
                                                                                                        'type': 'object'}]},
                                                                                   'type': 'array'},
                                                                       'question': {'description': '问题文本',
                                                                                    'type': 'string'}},
                                                        'required': ['options'],
                                                        'type': 'object'},
                                              'type': 'array'}},
                 'required': [],
                 'type': 'object'}},
 {'description': '上下文压缩（交接文档）：上下文过长或把工作交给后续时调用。提交背景、结论、文件路径与注意事项，保存摘要新版本并请求压缩当前上下文；下一轮（无论是否 '
                 '-n）自动新开会话并注入 <history>。待办留在 todo，不要复制进摘要；content 与 path 至少提供一个。',
  'name': 'compress_context',
  'parameters': {'properties': {'content': {'description': '摘要正文（Markdown）：背景、已完成工作、关键结论/路径、注意事项',
                                            'type': 'string'},
                                'path': {'description': '可选：本地文本文件，内容一并写入摘要', 'type': 'string'}},
                 'required': [],
                 'type': 'object'}},
 {'description': '工作状态：todo 是线程待办（未完成项跨会话继承），摘要记录已完成工作与背景。action：todo_list 查看；todo_add '
                 '增待办；todo_update 改内容/状态（需 base_version）；summary_get 查看摘要/版本（可分页）；summary_edit '
                 '局部替换或追加生成新版本（需 base_version；不传 old_text 则追加 new_text）。改摘要不压缩上下文，需要交接压缩用 '
                 'compress_context。<todo version=N> 是当时快照，以版本号最大的最新块为准。',
  'name': 'work_state',
  'parameters': {'properties': {'action': {'description': '要执行的动作',
                                           'enum': ['todo_list',
                                                    'todo_add',
                                                    'todo_update',
                                                    'summary_get',
                                                    'summary_edit'],
                                           'type': 'string'},
                                'base_version': {'description': '期望版本（修改时必填）；summary_get 时为要查看的版本',
                                                 'type': 'integer'},
                                'id': {'description': '单个 todo 短编号（如 3/#3）', 'type': 'string'},
                                'items': {'description': 'todo_add: [{content}]；todo_update: [{id, '
                                                         'content?, status?}]',
                                          'items': {'properties': {'content': {'description': '待办内容',
                                                                               'type': 'string'},
                                                                   'id': {'description': '短编号（如 '
                                                                                         '3/#3）',
                                                                          'type': 'string'},
                                                                   'status': {'description': '待办状态',
                                                                              'enum': ['pending',
                                                                                       'in_progress',
                                                                                       'done',
                                                                                       'cancelled'],
                                                                              'type': 'string'}},
                                                    'type': 'object'},
                                          'type': 'array'},
                                'max_chars': {'description': '单页最大字符数', 'type': 'integer'},
                                'new_text': {'description': '替换后的文本；无 old_text 时追加到末尾',
                                             'type': 'string'},
                                'offset': {'description': 'summary_get 起始偏移（字符）',
                                           'type': 'integer'},
                                'old_text': {'description': 'summary_edit 要替换的旧片段（须唯一匹配）',
                                             'type': 'string'},
                                'status': {'description': 'todo 状态',
                                           'enum': ['pending', 'in_progress', 'done', 'cancelled'],
                                           'type': 'string'}},
                 'required': ['action'],
                 'type': 'object'}}]
