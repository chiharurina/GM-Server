import sys
p = sys.argv[1] if len(sys.argv) > 1 else '/home/retrorewind/retrorewind/GM-Server/templates/index.html'
s = open(p, newline='').read()
nl = '\r\n' if '\r\n' in s else '\n'

def add(s, marker, room, action, label):
    if f"'{action}'" in s:
        print(action, 'already there')
        return s
    i = s.find(marker)
    if i < 0:
        raise SystemExit('not found: ' + marker)
    start = s.rfind('<button', 0, i)
    line_start = s.rfind('\n', 0, start) + 1
    block = nl.join([
        '    <button class="control-btn blue-btn"',
        f'            onclick="sendAction(\'{room}\', \'{action}\')">',
        f'        {label}',
        '    </button>', '', ''])
    print('added', action)
    return s[:line_start] + block + s[line_start:]

s = add(s, "sendAction('Room 4', 'demogorgon_show_1')", 'Room 4', 'st_ambience', 'ST AMBIENCE SOUNDS')
s = add(s, "sendAction('Room 3', 'tail_animation')", 'Room 3', 'temple_ambience', 'TEMPLE AMBIENCE')
open(p, 'w', newline='').write(s)
