with open('board/templates/board/task_board.html', 'r', encoding='utf-8') as f:
    content = f.read()

# Fix the template syntax
content = content.replace("task.status=='todo'", "task.status == 'todo'")
content = content.replace("task.status=='inprogress'", "task.status == 'inprogress'")
content = content.replace("task.status=='done'", "task.status == 'done'")

with open('board/templates/board/task_board.html', 'w', encoding='utf-8') as f:
    f.write(content)

print("✅ Template syntax fixed!")
