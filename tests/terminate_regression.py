from pathlib import Path
import re
from html.parser import HTMLParser
import sys
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from app.nemo_session import should_emit_terminate_summary, should_suppress_legacy_terminate_summary

class FormAudit(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids=[]
        self.labels=[]
        self.label_stack=[]
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if a.get('id'): self.ids.append(a['id'])
        if tag=='label':
            self.labels.append({'for':a.get('for'),'text':''})
            self.label_stack.append(len(self.labels)-1
)
        if tag in ('input','select','textarea'):
            for idx in self.label_stack:self.labels[idx]['text']+=' [field]'
    def handle_data(self,data):
        for idx in self.label_stack:self.labels[idx]['text']+=data.strip()
    def handle_endtag(self,tag):
        if tag=='label' and self.label_stack:self.label_stack.pop()

def test_terminate_policy():
    assistant_text='Pełna odpowiedź z wynikami.'
    terminate_text='Wybrałem te trzy nagłówki.'
    messages=[assistant_text]
    if should_emit_terminate_summary(assistant_text,terminate_text):messages.append(terminate_text)
    assert messages==[assistant_text]
    assistant_text=''
    messages=[]
    if should_emit_terminate_summary(assistant_text,terminate_text):messages.append(terminate_text)
    assert messages==[terminate_text]
    assert should_suppress_legacy_terminate_summary('pełna odpowiedź', True, terminate_text)
    assert not should_suppress_legacy_terminate_summary('', True, terminate_text)
    assert not should_suppress_legacy_terminate_summary('pełna odpowiedź', False, terminate_text)

def test_static_and_dynamic_ids_labels():
    ui=(ROOT/'app/ui.html').read_text()
    js=(ROOT/'app/static/nemo_addons.js').read_text()
    parser=FormAudit();parser.feed(ui)
    duplicate=[x for x in parser.ids if parser.ids.count(x)>1]
    assert not duplicate, f'duplicate static IDs: {duplicate}'
    for sid in ('nemo-skill-name','nemo-skill-new','nemo-skill-content','nemo-skill-save','nemo-skills-list'):
        assert ui.count('id="'+sid+'"')==1, sid
        assert 'id="'+sid+'"' not in js, f'dynamic duplicate injection: {sid}'
    dynamic_templates=re.findall(r'id="mcp-\$\{i\}-([a-z]+)"',ui)
    assert len(dynamic_templates)==7 and len(set(dynamic_templates))==7, dynamic_templates
    assert 'id="nemo-plan"' not in js and "el.className = 'nemo-plan'" in js
    assert 'id="nemo-ctx-bar"' not in js and "el.className = 'nemo-ctx-bar'" in js
    cache=re.search(r'20261202-[a-z0-9-]+',ui)
    assert cache and cache.group(0) in (ROOT/'app/static/nemo-sw.js').read_text()
    assert 'backdrop-filter' not in (ROOT/'app/static/nemo_addons.css').read_text()
    generated=[f'mcp-{idx}-{suffix}' for idx in (0,1) for suffix in dynamic_templates]
    generated += [f'mcpStatus_{idx}' for idx in (0,1)]
    assert len(generated)==len(set(generated))
    for field_id in ('temperature','maxTokens','llmTimeout','contextWindow'):
        assert f'for="{field_id}"' in ui and f'id="{field_id}"' in ui, field_id
    for suffix in dynamic_templates:
        expected_label=f'for="mcp-${{i}}-{suffix}"'
        assert expected_label in ui
    unassociated=[]
    for label in parser.labels:
        if label['for'] is None and '[field]' not in label['text']:
            unassociated.append(label['text'].strip())
    assert not unassociated, f'unassociated labels: {unassociated}'

if __name__=='__main__':
    test_terminate_policy()
    test_static_and_dynamic_ids_labels()
    print('TERMINATE + ID/LABEL REGRESSION: PASS=2 FAIL=0')
