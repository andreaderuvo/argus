// <imports> generated from what this file uses; edit the code, not this list
import { savePrefs } from '/js/core.js';
import { agentStates } from '/js/counts.js';
import { ask, confirmBox, confirmWithCheck, modal, toast } from '/js/dialogs.js';
import { el } from '/js/dom.js';
import { icon } from '/js/icons.js';
import { delJSON, getJSON, postJSON, serverInfo } from '/js/reconnect.js';
import { prefs } from '/js/state.js';
import { teamCanvas } from '/js/teamcanvas.js';
import { teamEditor } from '/js/teameditor.js';
import { drawGraph, edits } from '/js/teamgraph.js';
import { teamChat } from '/js/turnchat.js';
import { openProposedTeam } from '/js/wall.js';
import { t } from '/js/words.js';
// </imports>
/* ------------------------------------------------------------------ teams of agents */

/** A team, started in three questions and watched over the desk (the director: app/teams.py).
 *
 *  What to get done, who does what, how much it goes on alone. Everything else is suggested:
 *  the template from the words of the goal, the check from what is in the folder, an agent for
 *  each step from your launchers, a worktree for each one who changes code when the folder is a
 *  repository. The team is a graph (teamgraph.js), drawn as it is chosen; a click on a step edits
 *  it, and "save as my model" keeps the shape for next time. Over the desk the same graph, small
 *  and live, says whose turn it is.
 */

const ALONE = {
  // How much the agents may do without asking, said once for the team and turned into each
  // agent's own option (agentflags.py) — only where that agent's version offers it.
  ask: {},
  edit: { claude: 'edits', codex: 'workspace' },
  everything: { claude: 'skip', codex: 'yolo', gemini: 'yolo', agy: 'skip' },
};

// The models shown before "more…": what most goals need.
const FRONT = ['review', 'optimise', 'fix', 'write'];

const clone = (x) => JSON.parse(JSON.stringify(x));
const bare = (graph) => {
  // What a model keeps: the shape, not the sessions or folders of the last time it ran.
  const g = clone(graph);
  for (const n of g.nodes) { delete n.session; delete n.folder; delete n.state; delete n.outcome; }
  return g;
};

export async function teamSheet({ wsId, home, onStarted }) {
  const body = el('div', { className: 'sheetbody teambody' });
  let sheet;

  const goal = el('textarea', { className: 'teamgoal', rows: 3, spellcheck: true,
    placeholder: t('e.g. make the alignment faster without changing its results') });
  const cards = el('div', { className: 'teamcards' });
  // A filter over the cards: Argus's, yours, a pack's — by name, description, pack and roles.
  const find = el('input', { type: 'search', className: 'teamfind', spellcheck: false, autocapitalize: 'off',
    placeholder: t('find a team: name, role, pack…'), 'aria-label': t('find a team') });
  const picture = el('div', { className: 'teampicture' });
  const panel = el('div', { className: 'teamnode', hidden: true });
  const saveModel = el('button', { className: 'ghost', type: 'button', textContent: t('Save as my model') });
  const where = el('input', { type: 'text', className: 'startpath', value: home || '', spellcheck: false, autocapitalize: 'off',
    placeholder: t('the folder this team works in, e.g. ~/work/my-team — made if it does not exist') });
  const roles = el('div', { className: 'teamroles' });
  const alone = el('select', { className: 'setpick' }, [
    el('option', { value: 'ask', textContent: t('ask me before acting') }),
    el('option', { value: 'edit', textContent: t('edit files freely, ask for the rest'), selected: true }),
    el('option', { value: 'everything', textContent: t('everything, no questions') }),
  ]);
  // "Everything, no questions" said in red where it is chosen — a pack may suggest it, and the
  // person still sees it before Start.
  const danger = el('p', { className: 'error teamdanger', hidden: true,
    textContent: t('Everything, no questions: the agents run commands and change files without asking anyone (--dangerously-skip-permissions). Use it in a folder you can afford to lose.') });
  const paintDanger = () => { danger.hidden = alone.value !== 'everything'; };
  alone.addEventListener('change', paintDanger);
  const checkBox = el('div', { className: 'teamcheck' });
  const check = el('input', { type: 'text', className: 'startpath', spellcheck: false, autocapitalize: 'off' });
  check.setAttribute('list', 'teamchecks');       // an attribute only: the property is read-only
  const checkList = el('datalist', { id: 'teamchecks' });
  checkBox.append(
    el('label', { className: 'startlabel', textContent: t('the check') }),
    check, checkList,
    el('p', { className: 'hint', textContent: t('Argus runs it after every change, in a session of its own you can watch; its result decides, not an agent.') }),
  );
  const gate = el('div', { className: 'startradio teamgate', role: 'radiogroup' });
  const rounds = el('input', { type: 'number', min: 1, max: 30, value: 10, className: 'teamrounds' });
  // How the desk lays the team's windows out as its agents arrive: side by side, not stacked.
  const ringTurns = el('input', { type: 'checkbox', checked: false });
  const layout = el('select', { className: 'setpick' }, [
    el('option', { value: 'grid', textContent: t('as a grid'), selected: true }),
    el('option', { value: 'cols', textContent: t('in columns') }),
    el('option', { value: 'rows', textContent: t('in rows') }),
    el('option', { value: '', textContent: t('leave the desk as it is') }),
  ]);
  const why = el('p', { className: 'error', hidden: true });
  // Is this machine ready for these agents? Said before Start (app/readiness.py): a team on a real
  // machine had a Codex that could not report through the tool, and nothing had said so.
  const ready = el('div', { className: 'teamready', hidden: true });
  let readyAsk = 0;
  let readyTimer = 0;
  const checkReady = () => { clearTimeout(readyTimer); readyTimer = setTimeout(paintReady, 300); };
  const paintReady = async () => {
    const mine = ++readyAsk;
    const names = [...new Set(Object.values(picks).filter(Boolean))];
    if (!names.length) { ready.hidden = true; return; }
    let said;
    try { said = await getJSON(`/api/teams/ready?launchers=${encodeURIComponent(names.join(','))}`); } catch { return; }
    if (mine !== readyAsk) return;
    const rows = (said.launchers || []).flatMap((l) => l.notes.map((n) => ({ ...n, name: l.name })));
    ready.hidden = !rows.length;
    ready.replaceChildren(
      el('p', { className: 'teamreadyhead', textContent: t('Before you start') }),
      ...rows.map((n) => el('div', { className: `teamreadyrow ${n.level}` }, [
        el('span', {}, [el('b', { textContent: `${n.name}: ` }), el('span', { textContent: n.say ? t(n.say, n.values) : t(n.text) })]),
        n.fix ? el('button', { className: 'ghost inline', type: 'button',
          textContent: n.fix === 'codex-team-tools' ? t('Allow them') : t('Install / update'),
          onclick: async (e) => {
            e.target.disabled = true;
            try { await postJSON('/api/teams/ready/fix', { fix: n.fix }); toast(t('done — checked again')); } catch (err) { toast(err.message, true); }
            paintReady();
          } }) : null,
      ].filter(Boolean))),
    );
  };

  let templates = {};
  let roleNames = [];
  let conditions = [];
  let chosen = null;               // template key, or `mine:<name>`
  let pickedByHand = false;
  let graph = null;
  let selected = null;
  let launchers = [];
  let repository = null;
  const picks = {};                // agent step -> launcher name
  const copies = {};               // agent step -> its own worktree?

  for (const [value, label, hint] of [
    ['ask', t('Ask me at the end of each round'), t('you press Continue: the safest way to start')],
    ['auto', t('Go on, stop if something goes wrong'), t('two failed checks in a row, or the team asks for you')],
    ['goal', t('Go on until the goal'), t('until the judge says it is done, or the rounds run out')],
  ]) {
    const input = el('input', { type: 'radio', name: 'teamgate', value, checked: value === 'ask' });
    gate.append(el('label', { className: 'startchoice' }, [input, el('span', {}, [
      el('span', { className: 'name', textContent: label }), el('span', { className: 'meta', textContent: hint })])]));
  }

  const mine = () => prefs.teamModels || {};
  // A team read from YAML: the project's team.yaml, or a file you opened.
  let fileTeam = null;
  const myRoles = () => prefs.teamRoles || {};
  const choose = (key) => {
    chosen = key;
    graph = clone(key.startsWith('mine:') ? mine()[key.slice(5)] : key.startsWith('file:') ? fileTeam.graph : templates[key].graph);
    // A model may come with a goal (a pack's, a team.yaml's): it fills the box when the box is
    // empty or still holds the last suggestion — never over words you typed.
    const perm = key.startsWith('file:') ? fileTeam?.permissions : graph.permissions;
    if (perm && ALONE[perm]) { alone.value = perm; paintDanger(); }
    const suggested = key.startsWith('file:') ? fileTeam?.goal : graph.goal;
    if (suggested && (!goal.value.trim() || goal.value === goal.dataset.suggested)) {
      goal.value = suggested;
      goal.dataset.suggested = suggested;
    }
    selected = null;
    for (const n of graph.nodes) if (n.kind === 'agent' && copies[n.id] === undefined) copies[n.id] = !!n.worktree;
    drawAll();
  };

  let allCards = false;
  // Teams agents proposed and nobody has taken up yet (GET /api/teams `proposals`), wherever their
  // folder is: a card each, first, until started or dismissed.
  let proposals = [];
  find.addEventListener('input', () => drawCards());
  find.addEventListener('keydown', (e) => { if (e.key === 'Escape' && find.value) { e.preventDefault(); e.stopPropagation(); find.value = ''; drawCards(); } });
  const packOf = (model) => Object.entries(prefs.teamPacks || {}).find(([, w]) => w.models.includes(model))?.[0];
  const badgeKind = (key) => (key.startsWith('prop:') ? 'proposed' : key.startsWith('mine:') ? (packOf(key.slice(5)) ? 'pack' : 'mine') : key.startsWith('file:') ? 'file' : 'argus');
  const badgeWord = (key) => ({ argus: 'Argus', mine: t('yours'), pack: packOf(key.slice(5)), file: 'team.yaml', proposed: t('proposed') }[badgeKind(key)]);
  const drawCards = () => {
    const card = (key, label, hint, g, own) => el('button', {
      type: 'button', className: `teamcard${key === chosen ? ' on' : ''}${own ? ' mine' : ''}`,
      onclick: () => { pickedByHand = true; choose(key); },
    }, [
      // A model of yours can go: the ✕ forgets it (a template cannot, nor a team.yaml — that is a file).
      key.startsWith('mine:') ? el('span', {
        className: 'teamcardx', role: 'button', title: t('Forget this model'), textContent: '✕',
        onclick: async (e) => {
          e.stopPropagation();
          if (!await confirmBox(t('Forget this model'), t('{name} goes from your models. Teams already started from it are not touched.', { name: label }), t('Forget'))) return;
          const left = { ...mine() };
          delete left[key.slice(5)];
          prefs.teamModels = left;
          savePrefs();
          if (chosen === key) choose('optimise'); else drawCards();
        },
      }) : null,
      el('span', { className: 'name', textContent: label }),
      // Where it comes from, at a glance: Argus's own, yours, a pack's, or the project's file.
      el('span', { className: `teambadge ${badgeKind(key)}`, textContent: badgeWord(key) }),
      el('span', { className: 'meta', textContent: hint }),
      el('span', { className: 'teamflow', textContent: t('{n} agents', { n: g.nodes.filter((n) => n.kind === 'agent').length })
        + (g.nodes.some((n) => n.kind === 'check') ? ` · ${t('a check')}` : '') }),
    ].filter(Boolean));
    // Four shapes up front — the ones most goals need — and yours; the rest one press away, and
    // never hidden while chosen.
    // While filtering, every card that matches, wherever it would otherwise sit.
    const words = find.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const fits = (key, label, hint, g) => {
      if (!words.length) return true;
      const hay = [label, hint, badgeWord(key), key.split(':').pop(),
        ...g.nodes.flatMap((n) => [n.id, n.role || '', n.command || ''])].join(' ').toLowerCase();
      return words.every((w) => hay.includes(w));
    };
    const shown = Object.entries(templates).filter(([key]) => words.length || allCards || FRONT.includes(key) || key === chosen)
      .filter(([key, tpl]) => fits(key, t(tpl.label), t(tpl.hint), tpl.graph));
    const more = words.length ? 0 : Object.keys(templates).length - shown.length;
    // A proposal: its folder becomes the team's, and its team.yaml the chosen card. The ✕ takes it
    // off the list; the file stays in the folder.
    const proposalCard = (p) => {
      const c = card(`prop:${p.folder}`, p.name, t('by {who}, in {folder}', { who: p.by || t('an agent'), folder: p.folder }), p.graph, true);
      c.onclick = () => takeProposal(p);
      c.prepend(el('span', { className: 'teamcardx', role: 'button', title: t('Dismiss this proposal — its team.yaml stays in the folder'), textContent: '✕',
        onclick: async (e) => {
          e.stopPropagation();
          try { await delJSON(`/api/teams/proposals?folder=${encodeURIComponent(p.folder)}`); } catch (err) { toast(err.message, true); return; }
          proposals = proposals.filter((x) => x.folder !== p.folder);
          drawCards();
        } }));
      return c;
    };
    const list = [
      ...proposals.filter((p) => p.graph && p.file !== fileTeam?.where)
        .filter((p) => fits(`prop:${p.folder}`, p.name, `${p.by} ${p.folder} ${p.summary || ''}`, p.graph)).map(proposalCard),
      ...shown.map(([key, tpl]) => card(key, t(tpl.label), t(tpl.hint), tpl.graph)),
      ...Object.entries(mine()).filter(([name, g]) => fits(`mine:${name}`, name, packOf(name) ? t('from a pack') : t('your model'), g))
        .map(([name, g]) => card(`mine:${name}`, name, packOf(name) ? t('from a pack') : t('your model'), g, true)),
      ...(fileTeam && fits(`file:${fileTeam.name}`, fileTeam.name, fileTeam.where, fileTeam.graph)
        ? [card(`file:${fileTeam.name}`, fileTeam.name, fileTeam.where, fileTeam.graph, true)] : []),
    ];
    cards.replaceChildren(
      ...list,
      ...(words.length && !list.length ? [el('p', { className: 'hint teamnone', textContent: t('no team matches “{q}”', { q: find.value.trim() }) })] : []),
      ...(more ? [el('button', { type: 'button', className: 'teamcard teammore', onclick: () => { allCards = true; drawCards(); } }, [
        el('span', { className: 'name', textContent: t('{n} more…', { n: more }) }),
        el('span', { className: 'meta', textContent: t('tournament, split the work, feature with tests') })])] : []),
    );
  };

  const drawPicture = () => {
    picture.replaceChildren(drawGraph(graph, { selected, onPick: (id) => { pickedByHand = true; selected = selected === id ? null : id; drawPicture(); drawPanel(); } }));
    checkBox.hidden = !graph.nodes.some((n) => n.kind === 'check' && !n.command);
  };

  const agentsOnly = () => launchers.filter((l) => l.agent && l.available !== false);
  const drawRoles = () => {
    const agents = agentsOnly();
    roles.replaceChildren();
    if (!agents.length) {
      roles.append(el('p', { className: 'hint', textContent: t('No agent among your launchers yet — add Claude Code or Codex in Settings.') }));
      advanced.open = true;
      return;
    }
    graph.nodes.filter((n) => n.kind === 'agent').forEach((n, i) => {
      // A different agent per step where there is more than one: two minds, not one twice.
      if (!picks[n.id] || !agents.some((a) => a.name === picks[n.id])) picks[n.id] = (agents[i % agents.length] || agents[0]).name;
      const sel = el('select', { className: 'setpick' }, agents.map((a) => el('option', { value: a.name, textContent: a.name, selected: a.name === picks[n.id] })));
      sel.onchange = () => { picks[n.id] = sel.value; checkReady(); };
      const row = el('div', { className: 'teamrole' }, [
        el('span', { className: 'teamrolename', textContent: n.id, title: t(n.role || 'agent') }), sel]);
      if (repository) {
        const box = el('input', { type: 'checkbox', checked: !!copies[n.id] });
        box.onchange = () => { copies[n.id] = box.checked; };
        row.append(el('label', { className: 'teamcopy', title: t('a git worktree on its own branch: your checkout is not touched') }, [box, el('span', { textContent: t('in its own copy') })]));
      }
      roles.append(row);
    });
    checkReady();
  };

  // The selected step: what it is, its arrows, and what can be added around it.
  const drawPanel = () => {
    const n = graph.nodes.find((m) => m.id === selected);
    panel.hidden = !n;
    if (!n) return;
    const redraw = () => { drawPicture(); drawPanel(); drawRoles(); };
    const name = el('input', { type: 'text', className: 'teamname-in', value: n.id, spellcheck: false });
    name.onchange = () => {
      const to = name.value.trim().toLowerCase().replace(/[^a-z0-9-]+/g, '-');
      const was = n.id;
      if (edits.rename(graph, was, to)) {
        for (const map of [picks, copies]) if (was in map) { map[to] = map[was]; delete map[was]; }
        selected = to;
      }
      redraw();
    };
    const fields = [el('label', { className: 'teamfield' }, [el('span', { textContent: t('name') }), name])];
    if (n.kind === 'agent') {
      // The roles Argus knows, then yours: a role of your own is a name and a duty (and whether it
      // judges), kept with the preferences, so it is on offer in every team on every device.
      const own = myRoles();
      const role = el('select', { className: 'setpick' }, [
        ...roleNames.map((r) => el('option', { value: r, textContent: t(r), selected: r === n.role })),
        ...(Object.keys(own).length ? [el('optgroup', { label: t('your roles') },
          Object.keys(own).sort().map((r) => el('option', { value: r, textContent: r, selected: r === n.role })))] : []),
      ]);
      role.onchange = () => {
        n.role = role.value;
        const mine = myRoles()[n.role];
        if (mine) { n.duty = mine.duty; n.judge = !!mine.judge; }
        redraw();
      };
      const judge = el('input', { type: 'checkbox', checked: !!n.judge });
      judge.onchange = () => { n.judge = judge.checked; redraw(); };
      const duty = el('textarea', { rows: 3, className: 'teamduty', value: n.duty || '', placeholder: t('what this one does — leave empty for the role’s usual duty') });
      duty.oninput = () => { n.duty = duty.value.trim() || undefined; };
      const keep = el('button', { type: 'button', className: 'ghost teamadd', textContent: t('Save as a role of mine') });
      keep.onclick = async () => {
        if (!n.duty) { toast(t('write what it does first, then save it as a role'), true); duty.focus(); return; }
        const said = await ask(t('A name for this role'), n.role && !roleNames.includes(n.role) ? n.role : '', t('Save'));
        const name = (said || '').trim().toLowerCase().replace(/[^a-z0-9 -]+/g, '').slice(0, 30).trim();
        if (!name) return;
        prefs.teamRoles = { ...myRoles(), [name]: { duty: n.duty, judge: !!n.judge } };
        savePrefs();
        n.role = name;
        toast(t('saved as {name}', { name }));
        redraw();
      };
      const forget = myRoles()[n.role] ? el('button', { type: 'button', className: 'ghost teamadd', textContent: t('Forget this role'),
        onclick: async () => {
          if (!await confirmBox(t('Forget this role'), t('{name} goes from your roles. Steps that use it keep their duty.', { name: n.role }), t('Forget'))) return;
          const left = { ...myRoles() };
          delete left[n.role];
          prefs.teamRoles = left;
          savePrefs();
          redraw();
        } }) : null;
      fields.push(
        el('label', { className: 'teamfield' }, [el('span', { textContent: t('role') }), role]),
        el('label', { className: 'teamfield check' }, [judge, el('span', { textContent: t('judges: ends its turn with OK, REDO, DONE or BLOCKED') })]),
        duty,
        el('div', { className: 'teamactions' }, [keep, forget,
          el('span', { className: 'hint', textContent: t('a duty can name the agent’s own skills: “use your /security-review skill on the diff”') })]),
      );
    } else if (n.kind === 'check') {
      const command = el('input', { type: 'text', className: 'startpath', value: n.command || '', spellcheck: false, placeholder: t('the team’s check') });
      command.oninput = () => { n.command = command.value.trim() || undefined; drawPicture(); };
      const agents = graph.nodes.filter((m) => m.kind === 'agent');
      const of = el('select', { className: 'setpick' }, [el('option', { value: '', textContent: t('the project folder') }),
        ...agents.map((a) => el('option', { value: a.id, textContent: a.id, selected: a.id === n.of }))]);
      of.onchange = () => { n.of = of.value || undefined; redraw(); };
      fields.push(el('label', { className: 'teamfield' }, [el('span', { textContent: t('command') }), command]),
        el('label', { className: 'teamfield' }, [el('span', { textContent: t('checks the work of') }), of]));
    }
    // Its arrows out.
    const outs = graph.edges.filter((e) => e.from === n.id);
    const arrows = el('div', { className: 'teamarrows' }, [el('span', { className: 'startoptname', textContent: t('after it') })]);
    for (const e of outs) {
      const when = el('select', { className: 'setpick' }, conditions.map((c) => el('option', { value: c, textContent: c === 'always' ? t('always') : t('if {c}', { c }), selected: c === e.when })));
      when.onchange = () => { e.when = when.value; redraw(); };
      const to = el('select', { className: 'setpick' }, graph.nodes.map((m) => el('option', { value: m.id, textContent: m.id, selected: m.id === e.to })));
      to.onchange = () => { e.to = to.value; redraw(); };
      arrows.append(el('div', { className: 'teamarrow-row' }, [when, el('span', { textContent: '→' }), to,
        el('button', { type: 'button', className: 'ghost', title: t('Remove this arrow'), onclick: () => { graph.edges.splice(graph.edges.indexOf(e), 1); redraw(); } }, icon('close'))]));
    }
    if (n.kind !== 'end') {
      arrows.append(el('button', { type: 'button', className: 'ghost teamadd', textContent: t('+ an arrow'), onclick: () => {
        graph.edges.push({ from: n.id, to: (graph.nodes.find((m) => m.id !== n.id) || n).id, when: 'always' });
        redraw();
      } }));
    }
    const act = (label, fn) => el('button', { type: 'button', className: 'ghost teamadd', textContent: label, onclick: () => { fn(); redraw(); } });
    const startHere = el('input', { type: 'checkbox', checked: (graph.start || []).includes(n.id) });
    startHere.onchange = () => {
      graph.start = startHere.checked ? [...new Set([...(graph.start || []), n.id])] : (graph.start || []).filter((s) => s !== n.id);
      redraw();
    };
    const actions = el('div', { className: 'teamactions' }, [
      n.kind !== 'end' ? act(t('+ agent after'), () => { selected = edits.after(graph, n.id, { id: 'agent', kind: 'agent', role: 'executor' }); }) : null,
      n.kind === 'agent' ? act(t('+ agent in parallel'), () => { selected = edits.beside(graph, n.id, { id: `${n.id}-b`, kind: 'agent', role: n.role, judge: n.judge }); copies[selected] = copies[n.id]; }) : null,
      n.kind === 'agent' ? act(t('+ check after'), () => { selected = edits.after(graph, n.id, { id: 'check', kind: 'check', of: n.id }); }) : null,
      n.kind !== 'end' ? act(t('+ join after'), () => { selected = edits.after(graph, n.id, { id: 'join', kind: 'join' }); }) : null,
      n.kind !== 'end' ? el('label', { className: 'teamfield check' }, [startHere, el('span', { textContent: t('the team starts here') })]) : null,
      act(t('Remove this step'), () => { edits.remove(graph, n.id); selected = null; }),
    ].filter(Boolean));
    panel.replaceChildren(el('div', { className: 'teamnodehead' }, [
      el('span', { className: 'name', textContent: { agent: t('an agent'), check: t('a check'), join: t('a join: waits for every arrow in'), end: t('the end: the goal is met') }[n.kind] }),
    ]), ...fields, arrows, actions);
  };

  const drawAll = () => { drawCards(); drawPicture(); drawPanel(); drawRoles(); };

  saveModel.onclick = async () => {
    const name = await ask(t('Save this team as a model'), '', t('Save'));
    if (!name) return;
    // The model keeps what the agents may do, as chosen now: it comes back with the card.
    prefs.teamModels = { ...mine(), [name.trim()]: { ...bare(graph), permissions: alone.value } };
    savePrefs();
    chosen = `mine:${name.trim()}`;
    drawCards();
    toast(t('saved as {name}', { name: name.trim() }));
  };

  /* Packs: roles and models in one file, to share or to download (examples/team-packs/ in the
   *  repository). Taken in only when you choose one, into your own preferences; a name you
   *  already have is kept as yours, and what the server refused is said with its reason. */
  const picker = el('input', { type: 'file', accept: '.json,.yaml,.yml,application/json', hidden: true, className: 'teampackfile' });
  const takeProposal = (p) => {
    where.value = p.folder;
    takeTeam(p, p.file);
    needFolder();
    suggest();
  };
  const takeTeam = (said, where) => {
    fileTeam = { ...said, where };
    pickedByHand = true;
    choose(`file:${said.name}`);
    if (said.gate) for (const r of gate.querySelectorAll('input')) r.checked = r.value === said.gate;
    if (said.rounds) rounds.value = said.rounds;
    if (said.goal && !goal.value.trim()) goal.value = said.goal;
  };
  // Take a pack in: what the server let through goes into your preferences, a name you already
  // have stays yours, and what was refused is said with its reason.
  const takePack = async (doc) => {
    const said = await postJSON('/api/teams/pack', doc);
    const roles = myRoles();
    const models = mine();
    const kept = [];
    let took = 0;
    // What this pack brought, remembered, so "Remove a pack…" takes back exactly that and never
    // a role or model you had before it (those are the `kept` ones, not recorded).
    const brought = { roles: [], models: [] };
    for (const [name, role] of Object.entries(said.roles)) {
      if (roles[name]) kept.push(name); else { roles[name] = role; brought.roles.push(name); took++; }
    }
    for (const [name, g] of Object.entries(said.models)) {
      if (models[name]) kept.push(name); else { models[name] = g; brought.models.push(name); took++; }
    }
    prefs.teamRoles = roles;
    prefs.teamModels = models;
    if (took) {
      const was = (prefs.teamPacks || {})[said.name] || { roles: [], models: [] };
      prefs.teamPacks = { ...(prefs.teamPacks || {}), [said.name]: {
        roles: [...new Set([...was.roles, ...brought.roles])], models: [...new Set([...was.models, ...brought.models])] } };
    }
    savePrefs();
    drawAll();
    const parts = [t('{pack}: {n} roles and models taken in', { pack: said.name, n: took })];
    if (kept.length) parts.push(t('yours kept: {names}', { names: kept.join(', ') }));
    if (said.refused.length) parts.push(t('refused: {what}', { what: said.refused.map((r) => `${r.what} (${r.why})`).join('; ') }));
    toast(parts.join(' · '), !!said.refused.length);
  };
  picker.onchange = async () => {
    const file = picker.files[0];
    picker.value = '';
    if (!file) return;
    try {
      const text = await file.text();
      let doc = null;
      try { doc = JSON.parse(text); } catch { /* YAML, a pack or a team */ }
      if (!doc && !/argus_team_pack/.test(text)) {
        takeTeam(await postJSON('/api/teams/yaml', { text }), file.name);
        toast(t('{name}: the team is in the picture — change it, or start it', { name: file.name }));
        return;
      }
      await takePack(doc || { text });
    } catch (e) {
      toast(e instanceof SyntaxError ? t('that file is not JSON') : e.message, true);
    }
  };
  const importPack = el('button', { className: 'ghost', type: 'button', textContent: t('Open a file…'),
    title: t('A team written as YAML, or a pack of roles and models (JSON or YAML) — yours to keep, never a default'), onclick: () => picker.click() });
  const saveYaml = el('button', { className: 'ghost', type: 'button', textContent: t('Save as YAML'),
    title: t('This team as a team.yaml to keep in the project, under git'), onclick: async () => {
      try {
        const said = await postJSON('/api/teams/yaml', { graph: bare(graph), name: chosen?.split(':').pop() || 'my team' });
        const a = el('a', { href: URL.createObjectURL(new Blob([said.text], { type: 'text/yaml' })), download: 'team.yaml' });
        document.body.append(a);
        a.click();
        a.remove();
      } catch (e) { toast(e.message, true); }
    } });
  // The examples this copy ships, one press each: nothing to find or download.
  const examples = el('button', { className: 'ghost', type: 'button', textContent: t('Examples…'),
    title: t('Ready-made packs of roles and models — taken in only if you pick one'), onclick: async () => {
      let packs = [];
      try { packs = (await getJSON('/api/teams/packs')).packs || []; } catch (e) { toast(e.message, true); return; }
      const box = el('div', { className: 'sheetbody' }, packs.map((p) => el('button', {
        className: 'ghost block teamexample', type: 'button',
        onclick: async () => { list.close(); try { await takePack(p.pack); } catch (e) { toast(e.message, true); } },
      }, [el('span', { className: 'name', textContent: p.name }), el('span', { className: 'meta', textContent: p.description })])));
      const list = modal(t('Example packs'), box, [el('button', { className: 'ghost', textContent: t('Close'), onclick: () => list.close() })]);
    } });
  // Take a pack back out: the roles and models it brought, and nothing you had of your own.
  const removePack = el('button', { className: 'ghost', type: 'button', textContent: t('Remove a pack…'),
    title: t('Take back the roles and models a pack brought'), onclick: () => {
      const packs = Object.entries(prefs.teamPacks || {});
      if (!packs.length) { toast(t('no pack imported')); return; }
      const box = el('div', { className: 'sheetbody' }, packs.map(([name, what]) => el('button', {
        className: 'ghost block teamexample', type: 'button',
        onclick: async () => {
          list.close();
          if (!await confirmBox(t('Remove a pack…'), t('{name}: {n} roles and models go. Teams already started are not touched.', { name, n: what.roles.length + what.models.length }), t('Remove'))) return;
          const roles = { ...myRoles() };
          const models = { ...mine() };
          for (const r of what.roles) delete roles[r];
          for (const m of what.models) delete models[m];
          const packsLeft = { ...prefs.teamPacks };
          delete packsLeft[name];
          prefs.teamRoles = roles;
          prefs.teamModels = models;
          prefs.teamPacks = packsLeft;
          savePrefs();
          if (chosen?.startsWith('mine:') && !models[chosen.slice(5)]) choose('optimise'); else drawAll();
          toast(t('{name} removed', { name }));
        },
      }, [el('span', { className: 'name', textContent: name }),
        el('span', { className: 'meta', textContent: [...what.models, ...what.roles].join(', ') })])));
      const list = modal(t('Remove a pack…'), box, [el('button', { className: 'ghost', textContent: t('Close'), onclick: () => list.close() })]);
    } });
  // The team as text: a Mermaid flowchart (drawn live while you type) or YAML (everything, duties
  // included), edited by hand and applied back to the picture.
  const editText = el('button', { className: 'ghost', type: 'button', textContent: t('Draw or write'),
    title: t('Draw the team with blocks and arrows, or write it as Mermaid or YAML — each follows the other'), onclick: async () => {
      const name = chosen?.split(':').pop() || 'my team';
      const texts = {};
      try {
        texts.mermaid = (await postJSON('/api/teams/mermaid', { graph: bare(graph) })).text;
        texts.yaml = (await postJSON('/api/teams/yaml', { graph: bare(graph), name })).text;
      } catch (e) { toast(e.message, true); return; }
      let mode = prefs.teamTextMode === 'yaml' ? 'yaml' : 'mermaid';
      let drawn = null;                     // the graph the text says, once it reads without errors
      let extra = {};                       // what the text also says: goal, gate, rounds, permissions
      let lit = null;                       // the step the cursor is on, lit in the picture
      let wrote = null;                      // the text the canvas wrote last: reading it back draws nothing
      const help = el('p', { className: 'hint teamtexthelp' });
      const tabs = el('div', { className: 'segmented teamtexttabs', role: 'tablist' });
      const apply = el('button', { className: 'primary inline', textContent: t('Apply') });
      // Drawn by hand (teamcanvas.js) or typed (teameditor.js): each writes the other.
      const canvas = teamCanvas({
        graph: bare(graph),
        roles: Object.fromEntries(roleNames.map((r) => [r, ''])),
        onSelect: (id) => { lit = id; ed.reveal(id); },
        onChange: async (g) => {
          try {
            const said = await postJSON('/api/teams/convert', { graph: g, to: mode, base: ed.value, name });
            wrote = said.text;
            ed.setBase(g);
            ed.value = said.text;
          } catch (e) { toast(e.message, true); }
        },
      });
      const preview = canvas.node;
      // Every problem on its line, a fix where one is obvious, completion from the schema
      // (teameditor.js); the canvas follows whatever reads.
      const ed = teamEditor({
        text: texts[mode], format: mode, base: bare(graph),
        onLint: (said) => {
          if (said.ok && said.graph) {
            drawn = said.graph;
            extra = said;
            if (ed.value !== wrote) canvas.set(said.graph);
          }
          // What was typed and does not read would be overwritten by a drawing: wait for it.
          canvas.lock(!said.ok && ed.value !== wrote);
          apply.disabled = !said.ok;
          apply.title = said.ok ? '' : t('fix the errors first');
        },
        onCaret: (id) => { lit = id; canvas.select(id); },
        onSave: () => apply.click(),
      });
      ed.node.style.setProperty('--te-height', 'min(26rem, 52vh)');
      // Typing makes the last verdict old: Apply asks again rather than refusing on a stale one.
      ed.input.addEventListener('input', () => { apply.disabled = false; apply.title = ''; });
      const show = (m) => {
        const was = mode;
        mode = m;
        prefs.teamTextMode = m;
        savePrefs();
        help.textContent = m === 'mermaid'
          ? t('A Mermaid flowchart: id["role"] an agent (add "· judges" for a judge), id{{"command"}} a check, id{join} a join, done the end. Arrows: a --> b, a -->|PASS| b, a -->|OK, REDO| b, a --> b & c. Duties are kept from the team; edit them in YAML.')
          : t('The whole team as YAML: steps, duties, arrows, the goal, the gate and the rounds.');
        for (const b of tabs.children) b.setAttribute('aria-selected', String(b._mode === m));
        if (drawn && m !== was) {
          // Carry what was typed across: the other text is regenerated from the graph it read to.
          postJSON(m === 'mermaid' ? '/api/teams/mermaid' : '/api/teams/yaml', { graph: bare(drawn), name })
            .then((said) => ed.setFormat(m, said.text)).catch(() => ed.setFormat(m, texts[m]));
        } else if (m !== was) ed.setFormat(m, texts[m]);
      };
      tabs.append(...[['mermaid', t('Diagram (Mermaid)')], ['yaml', 'YAML']].map(([m, label]) =>
        Object.assign(el('button', { type: 'button', role: 'tab', textContent: label, onclick: () => show(m) }), { _mode: m })));
      apply.onclick = async () => {
        const said = await ed.lint();
        if (!said.ok || !said.graph) { toast(t('fix the errors first'), true); return; }
        graph = said.graph;
        if (extra.goal && !goal.value.trim()) goal.value = extra.goal;
        // What the text says about how the team runs, as a team.yaml card would bring it.
        if (extra.gate) for (const r of gate.querySelectorAll('input')) r.checked = r.value === extra.gate;
        if (extra.rounds) rounds.value = extra.rounds;
        if (extra.permissions && ALONE[extra.permissions]) { alone.value = extra.permissions; paintDanger(); }
        selected = null;
        for (const n of graph.nodes) if (n.kind === 'agent' && copies[n.id] === undefined) copies[n.id] = !!n.worktree;
        drawAll();
        sheet3.close();
        toast(t('applied — save it as a model to keep it'));
      };
      const sheet3 = modal(t('Draw or write the team'), el('div', { className: 'sheetbody teamtext' }, [tabs, help, el('div', { className: 'teamtextsplit' }, [ed.node, preview])]), [
        el('button', { className: 'ghost', textContent: t('Copy'), onclick: () => navigator.clipboard?.writeText(ed.value).then(() => toast(t('copied')), () => {}) }),
        el('button', { className: 'ghost', textContent: t('Cancel'), onclick: () => sheet3.close() }),
        apply,
      ]);
      sheet3.classList.add('teamsheet');
      show(mode);
      for (const b of tabs.children) b.setAttribute('aria-selected', String(b._mode === mode));
      ed.focus();
    } });
  const exportPack = el('button', { className: 'ghost', type: 'button', textContent: t('Export mine'),
    title: t('Your roles and models, as a pack to share'), onclick: () => {
      const pack = { argus_team_pack: 1, name: t('my team pack'), description: '', roles: myRoles(), models: mine() };
      const blob = new Blob([JSON.stringify(pack, null, 1)], { type: 'application/json' });
      const a = el('a', { href: URL.createObjectURL(blob), download: 'argus-team-pack.json' });
      document.body.append(a);
      a.click();
      a.remove();
    } });

  // What the goal and the folder suggest, asked as they change and never overriding a choice made by hand.
  let asking = 0;
  let outside = false;
  const placeLine = el('p', { className: 'hint teamplace none', textContent: t('Choose the folder the team works in — it is made if it does not exist.') });
  // A folder chosen by walking to it, inside what Argus serves, or a new one under any of them.
  const choose_ = el('button', { className: 'ghost', type: 'button', textContent: t('Choose…'), onclick: () => pickFolder() });
  const pickFolder = async () => {
    const info = await serverInfo().catch(() => ({}));
    const roots = info.roots || [];
    let at = where.value.trim() && !outside ? where.value.trim() : (home || roots[0] || '/');
    const body = el('div', { className: 'sheetbody folderpick' });
    let sheet2;
    const draw = async () => {
      let list = [];
      try { list = (await getJSON(`/api/files?path=${encodeURIComponent(at)}`)).filter((x) => x.type === 'directory' && !x.name.startsWith('.')); } catch (e) { toast(e.message, true); }
      const up = at.replace(/\/[^/]+\/?$/, '') || '/';
      const inRoots = roots.some((r) => up === r || up.startsWith(r.endsWith('/') ? r : `${r}/`));
      const nameBox = el('input', { type: 'text', className: 'startpath', placeholder: t('a new folder here'), spellcheck: false });
      body.replaceChildren(
        el('p', { className: 'folderat', textContent: at }),
        el('div', { className: 'folderrow' }, [
          inRoots ? el('button', { className: 'ghost', type: 'button', textContent: '↑ ..', onclick: () => { at = up; draw(); } }) : null,
          ...roots.filter((r) => r !== at).map((r) => el('button', { className: 'ghost', type: 'button', textContent: r, onclick: () => { at = r; draw(); } })),
        ].filter(Boolean)),
        el('div', { className: 'folderlist' }, list.length ? list.map((d) => el('button', {
          className: 'ghost block', type: 'button', textContent: `${d.name}/`, onclick: () => { at = d.path; draw(); },
        })) : [el('p', { className: 'hint', textContent: t('no folders in here') })]),
        el('div', { className: 'folderrow' }, [nameBox, el('button', { className: 'ghost', type: 'button', textContent: t('New folder here'),
          onclick: () => {
            const name = nameBox.value.trim().replace(/[/\\]/g, '');
            if (!name) return nameBox.focus();
            where.value = `${at.replace(/\/$/, '')}/${name}`;
            sheet2.close();
            suggest();
          } })]),
      );
    };
    sheet2 = modal(t('The team’s folder'), body, [
      el('button', { className: 'ghost', textContent: t('Cancel'), onclick: () => sheet2.close() }),
      el('button', { className: 'primary inline', textContent: t('Use this folder'), onclick: () => { where.value = at; sheet2.close(); suggest(); } }),
    ]);
    draw();
  };
  const suggest = async () => {
    const mineAsk = ++asking;
    try {
      const said = await getJSON(`/api/teams/suggest?path=${encodeURIComponent(where.value.trim())}&goal=${encodeURIComponent(goal.value)}`);
      if (mineAsk !== asking) return;
      repository = said.repository;
      // Under the folder box: there, to be made, or outside what Argus serves — said while you
      // type rather than as a refusal at Start.
      const p = said.place || { state: 'none' };
      placeLine.className = `hint teamplace ${p.state}`;
      placeLine.textContent = {
        none: t('Choose the folder the team works in — it is made if it does not exist.'),
        exists: said.repository ? t('the folder is there, in a git repository') : t('the folder is there'),
        new: t('it does not exist yet: it will be made when the team starts'),
        outside: t('outside the folders Argus serves ({roots}) — choose one inside', { roots: (p.roots || []).join(', ') }),
      }[p.state] || '';
      outside = p.state === 'outside';
      needFolder();
      if (said.team_file?.graph && fileTeam?.where !== said.team_file.file) {
        takeTeam(said.team_file, said.team_file.file);
      } else if (said.team_file?.error) {
        toast(t('{file}: {why}', { file: said.team_file.file, why: said.team_file.error }), true);
      }
      // Never once the person has picked a card or opened a step: a late suggestion replaced the team, and
      // closed the step being edited, under their hands (seen on a slow runner, 2026-11-19).
      if (!pickedByHand && said.template && said.template !== chosen && templates[said.template]) choose(said.template);
      checkList.replaceChildren(...(said.checks || []).map((c) => el('option', { value: c })));
      if (!check.dataset.touched && said.checks?.length) check.value = said.checks[said.checks.length - 1];
      drawRoles();
    } catch { /* suggestions are a convenience */ }
  };
  let typing = null;
  goal.oninput = () => { clearTimeout(typing); typing = setTimeout(suggest, 450); };
  where.onchange = suggest;
  let whereTyping = null;
  where.addEventListener('input', () => { clearTimeout(whereTyping); whereTyping = setTimeout(suggest, 350); });
  check.oninput = () => { check.dataset.touched = '1'; };

  // Up front, the three things every team needs: the goal, its shape, the folder. Who runs each
  // step, what they may do, how long it goes on alone and the files behind a team are good as
  // suggested, and wait under "More" — opened by itself when something there needs you.
  const advanced = el('details', { className: 'teamadvanced' }, [
    el('summary', { textContent: t('More: who runs each step, permissions, rounds, files and packs') }),
    el('label', { className: 'startlabel', textContent: t('who does what') }), roles,
    el('div', { className: 'startopt inline' }, [el('span', { className: 'startoptname', textContent: t('What they may do without asking') }), alone]),
    el('label', { className: 'startlabel', textContent: t('how much it goes on alone') }), gate,
    el('div', { className: 'startopt inline' }, [el('span', { className: 'startoptname', textContent: t('At most, rounds') }), rounds]),
    el('div', { className: 'startopt inline' }, [el('span', { className: 'startoptname', textContent: t('Arrange the desk') }), layout]),
    // Its agents' turns ending is the director's business: off by default, a team that runs alone
    // rang (and lit "Got it, all") at every turn of every agent. A permission still rings.
    el('label', { className: 'startopt inline teamquiet' }, [ringTurns, el('span', { className: 'startoptname', textContent: t('Ring me when each agent ends its turn') }),
      el('span', { className: 'hint', textContent: t('off: only when the team needs you, or an agent asks for a permission') })]),
    el('label', { className: 'startlabel', textContent: t('the team as a file') }),
    el('span', { className: 'teampackbtns' }, [saveYaml, examples, importPack, removePack, exportPack, picker]),
  ]);
  body.append(
    el('label', { className: 'startlabel', textContent: t('what should the team get done?') }), goal,
    find, cards,
    el('div', { className: 'teampicturehead' }, [
      el('label', { className: 'startlabel', textContent: t('the team — click a step to change it') }),
      el('span', { className: 'teampackbtns' }, [saveModel, editText])]),
    picture, panel,
    el('label', { className: 'startlabel', textContent: t('in') }), el('div', { className: 'folderrow' }, [where, choose_]), placeLine,
    checkBox,
    danger,
    advanced,
    ready,
    why,
  );

  const go = el('button', { className: 'primary inline', textContent: t('Start the team') });
  sheet = modal(t('A team of agents'), body, [
    el('button', { className: 'ghost', textContent: t('Cancel'), onclick: () => sheet.close() }),
    go,
  ]);
  sheet.classList.add('teamsheet');               // wide enough for a graph of six columns
  goal.focus();

  // The folder is required: the start stays off until there is one.
  const needFolder = () => { go.disabled = !where.value.trim() || outside; };
  where.addEventListener('input', needFolder);
  needFolder();

  go.onclick = async () => {
    why.hidden = true;
    if (!goal.value.trim()) { why.textContent = t('Say what the team should get done.'); why.hidden = false; return goal.focus(); }
    if (!where.value.trim()) { why.textContent = t('Choose the folder the team works in — it is made if it does not exist.'); why.hidden = false; return where.focus(); }
    const level = ALONE[alone.value];
    const agentSpec = {};
    for (const n of graph.nodes.filter((m) => m.kind === 'agent')) {
      const launcher = launchers.find((l) => l.name === picks[n.id]);
      const want = level[launcher?.agent];
      const perm = launcher?.options?.find((o) => o.id === 'permissions');
      const options = want && perm?.choices.some((c) => c.value === want) ? { permissions: want } : {};
      agentSpec[n.id] = { launcher: picks[n.id], options, worktree: !!repository && !!copies[n.id] };
    }
    go.disabled = true;
    go.textContent = t('starting the agents…');
    try {
      const said = await postJSON('/api/teams', {
        // Named after the card chosen ("Kraken reversal (paper)" → Kraken-reversal-paper), not a
        // generic "Team"; the server numbers it if another team has the name.
        name: chosen?.includes(':') ? chosen.split(':').slice(1).join(':') : (templates[chosen]?.label || 'Team'),
        goal: goal.value.trim(), template: chosen?.startsWith('mine:') || chosen?.startsWith('file:') ? 'custom' : chosen, graph: bare(graph),
        path: where.value.trim(), agents: agentSpec, check: check.value.trim() || null,
        gate: gate.querySelector('input:checked')?.value || 'ask', max_rounds: Number(rounds.value) || 10, ws: wsId,
        ...(layout.value ? { layout: layout.value } : {}),
        quiet_agents: !ringTurns.checked,
        // The team file it came from, read again by Restart.
        ...(chosen?.startsWith('file:') && fileTeam?.file ? { file: fileTeam.file } : {}),
      });
      if (said.error || said.detail) throw new Error(said.error || said.detail);
      sheet.close();
      toast(t('the team has started: {first} has the first turn', { first: (said.team.start || []).join(', ') }));
      onStarted?.(said);
    } catch (e) {
      why.textContent = e.message || String(e);
      why.hidden = false;
      advanced.open = true;              // what to change is most often in there
      go.disabled = false;
      go.textContent = t('Start the team');
    }
  };

  try {
    const [list, more] = await Promise.all([getJSON('/api/teams'), getJSON('/api/launchers?versions=1')]);
    templates = list.templates || {};
    proposals = list.proposals || [];
    roleNames = list.roles || [];
    conditions = list.conditions || ['always'];
    launchers = more.launchers || [];
    choose(chosen || 'optimise');
    suggest();
  } catch (e) {
    why.textContent = e.message || String(e);
    why.hidden = false;
  }
}

/* ------------------------------------------------------------------ over the desk */

/** The team, small and live: its graph coloured by what each step is doing, the round, the last
 *  check, and the one thing to press. Asked every few seconds while the desk is on screen. */
/* A team, drawn: its line (name, round, last check, the buttons) and its graph, live. Shared by
 *  the line over the desk (no graph — a button opens the window) and the team's own window
 *  (the graph, large, with the story). */

// Stop, and — ticked — end every session of the team, agents and checks, with what runs in them.
// What it wrote stays: the log, the files, any worktree.
async function stopTeam(team, then) {
  const names = team.nodes.filter((n) => n.session).map((n) => n.session);
  const said = await confirmWithCheck(t('Stop the team'),
    t('{name} stops: nothing new starts. Its log and files stay.', { name: team.name }),
    t('also end its {n} session(s) — {names} — and everything running in them', { n: names.length, names: names.join(', ') }),
    t('Stop'));
  if (!said.ok) return;
  try {
    const done = await postJSON(`/api/teams/${team.id}/stop`, { kill: said.checked });
    if (done.ended?.length) toast(t('{n} session(s) ended', { n: done.ended.length }));
  } catch (e) { toast(e.message, true); }
  then();
}

/** Reset or restart, after saying exactly what will happen: the files that go (resolved from the
 *  team's `reset:`), the command, the log; for a restart also the sessions ended and the team file
 *  read again. Nothing is touched before the press. */
async function resetTeam(team, restart, then) {
  let plan;
  try { plan = await getJSON(`/api/teams/${team.id}/reset`); } catch (e) { toast(e.message, true); return; }
  const sessions = team.nodes.filter((n) => n.session).map((n) => n.session);
  const body = el('div', { className: 'sheetbody teamresetplan' }, [
    restart ? el('p', { textContent: t('{name} stops, its sessions end ({names}), it is reset as below, and it starts again from round 1 with new agents.', { name: team.name, names: sessions.join(', ') }) }) : null,
    restart && plan.file ? el('p', { className: 'hint', textContent: t('The team is read again from {file}.', { file: plan.file }) }) : null,
    plan.declared ? null : el('p', { className: 'hint', textContent: t('This team declares no reset: no file is deleted. Add `reset:` to its team file to say which files are a run’s state.') }),
    plan.files.length
      ? el('div', {}, [el('p', { className: 'warn', textContent: t('{n} file(s) deleted, in {folder}:', { n: plan.files.length, folder: plan.folder }) }),
        el('pre', { className: 'teamresetfiles', textContent: plan.files.join('\n') })])
      : (plan.declared ? el('p', { className: 'hint', textContent: t('No file matches the reset just now: nothing to delete.') }) : null),
    plan.run ? el('p', { textContent: t('Then runs: {command}', { command: plan.run }) }) : null,
    el('p', { className: 'hint', textContent: { archive: t('The log TEAM.argus.md is archived with today’s date.'), clear: t('The log TEAM.argus.md is deleted.'), keep: t('The log TEAM.argus.md is kept as it is.') }[plan.log] }),
  ].filter(Boolean));
  const ok = await new Promise((resolve) => {
    const d = modal(restart ? t('Restart the team') : t('Reset the team'), body, [
      el('button', { className: 'ghost', textContent: t('Cancel'), onclick: () => { d.close(); resolve(false); } }),
      el('button', { className: 'danger inline', textContent: restart ? t('Restart') : t('Reset'), onclick: () => { d.close(); resolve(true); } }),
    ]);
  });
  if (!ok) return;
  try {
    const said = await postJSON(`/api/teams/${team.id}/${restart ? 'restart' : 'reset'}`, {});
    const r = said.reset || said;
    toast(t('{n} file(s) deleted, the log {log}', { n: r.deleted?.length || 0, log: r.log }) + (restart ? ` — ${t('started again')}` : ''));
  } catch (e) { toast(e.message, true); }
  then();
}

function drawTeam(team, { graph, story, goal, chat, refresh, openLog, openTeam, toggleStory, toggleGoal, toggleChat }) {
  const act = async (action) => {
    try { await postJSON(`/api/teams/${team.id}/${action}`, {}); } catch (e) { toast(e.message, true); }
    refresh();
  };
  const live = team.status === 'running' || team.status === 'paused' || team.status === 'waiting-you';
  const says = {
    running: t('round {r} of {max}', { r: team.round, max: team.max_rounds }),
    paused: t('paused — the current turn finishes'),
    'waiting-you': team.phase === 'gate' ? t('round {r} done — continue?', { r: team.round - 1 }) : t('waiting for you'),
    done: t('done'), stopped: t('stopped'),
  }[team.status] || team.status;
  // Two groups, each a segmented set: what the team does (its controls) and how you look at it
  // (its views). An icon and a word on each — the marks every player has, read before the words.
  const tb = (glyph, label, extra = {}) => el('button', { type: 'button', ...extra, className: `teambtn ${extra.className || ''}` },
    [icon(glyph), el('span', { textContent: label })]);
  const controls = [];
  if (team.status === 'waiting-you' || team.status === 'paused') controls.push(tb('play', t('Continue'), { className: 'teamgo', onclick: () => act('go') }));
  if (team.status === 'running') controls.push(tb('pause', t('Pause'), { title: t('The turn under way finishes, then nothing new starts'), onclick: () => act('pause') }));
  if (live) controls.push(tb('stop', t('Stop'), { onclick: () => stopTeam(team, refresh) }));
  if (team.restartable) controls.push(tb('restart', t('Restart'), { title: t('Stop, reset, read the team file again, start from round 1'), onclick: () => resetTeam(team, true, refresh) }));
  if (!live) controls.push(tb('eraser', t('Reset'), { title: t('Delete what the team declares as a run’s state'), onclick: () => resetTeam(team, false, refresh) }));
  const views = [];
  if (toggleChat) views.push(tb('relay', t('Chat'), { className: chat ? 'on' : '', title: t('The turns as a conversation, with what each one changed'), onclick: toggleChat }));
  views.push(tb('file', t('Log'), { title: team.log, onclick: () => openLog(team.log) }));
  if (openTeam) views.push(tb('graph', t('Graph'), { className: 'teamopen', title: t('The team in a window of the desk, live'), onclick: () => openTeam(team) }));
  if (toggleGoal) views.push(tb('info', t('Goal'), { className: goal ? 'on' : '', title: t('What the team was asked to get done'), onclick: toggleGoal }));
  if (toggleStory && !chat) views.push(tb('story', t('Story'), { className: story ? 'on' : '', onclick: toggleStory }));
  const buttons = [
    controls.length ? el('span', { className: 'teamgroup' }, controls) : null,
    el('span', { className: 'teamgroup' }, views),
  ].filter(Boolean);
  if (!live) {
    buttons.push(el('button', { type: 'button', className: 'teambtn teamforget', title: t('Forget this team'), onclick: async () => { await delJSON(`/api/teams/${team.id}`); refresh(); } }, icon('close')));
  }
  const check = team.last_check
    ? el('span', { className: `teamlastcheck ${team.last_check.status === 'PASS' ? 'pass' : 'fail'}`,
      textContent: t('{node} {status} · {s}s', { node: team.last_check.node, status: team.last_check.status, s: team.last_check.seconds }) })
    : null;
  const line = el('div', { className: `teamline ${team.status}` }, [
    el('span', { className: 'teamname', textContent: team.name, title: team.goal }),
    el('span', { className: 'teamsays', textContent: says }),
    check,
    el('span', { className: 'grow' }),
    ...buttons,
  ].filter(Boolean));
  const out = [line];
  // The goal, whole, to read again — what every prompt starts from.
  if (goal) {
    out.push(el('div', { className: 'teamgoalbox' }, [
      el('span', { className: 'teamgoalhead' }, [icon('info'), el('span', { textContent: t('Goal') })]),
      el('p', { className: 'teamgoaltext', textContent: team.goal || '—' }),
      team.folder ? el('p', { className: 'meta', textContent: t('in {folder}', { folder: team.folder }) }) : null,
    ].filter(Boolean)));
  }
  if (graph) {
    const states = {};
    const outcomes = {};
    for (const n of team.nodes) {
      // An agent whose turn it is but who has gone quiet shows as waiting: that is what to look at.
      const st = n.session ? agentStates.get(n.session) : null;
      states[n.id] = n.state === 'running' && n.kind === 'agent' && st?.state === 'waiting' ? 'waiting' : n.state;
      if (n.outcome && n.outcome !== 'always') outcomes[n.id] = n.outcome;
    }
    out.push(el('div', { className: 'teamchain' }, [
      drawGraph({ nodes: team.nodes, edges: team.edges, start: team.start }, { small: graph === 'small', states, outcomes })]));
  }
  if (story && !chat) {
    out.push(el('ol', { className: 'teamstory' }, [...team.history].reverse().map((h) => el('li', {}, [
      el('span', { className: 'meta', textContent: new Date(h.at * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) }),
      el('span', { textContent: h.what }),
    ]))));
  }
  return out;
}

/** Every few seconds while `node` is on the page: the desk parks its parts while you are on another
 *  screen and puts them back, so being off screen for a while is not a reason to stop for good. */
/* /api/teams for everything on the page that wants it, one request per moment: every desk's strip
 *  and every team window asked on its own every 3 s, and redrew itself whether or not anything had
 *  changed (measured 2026-10-14, the optimisation pass). */
let teamsAsking = null;
let teamsHeard = null;
let teamsAt = 0;
export function teamsNow(fresh = 1500) {
  if (teamsAsking) return teamsAsking;
  if (teamsHeard && Date.now() - teamsAt < fresh) return Promise.resolve(teamsHeard);
  teamsAsking = getJSON('/api/teams')
    .then((said) => { teamsHeard = said; teamsAt = Date.now(); return said; })
    .finally(() => { teamsAsking = null; });
  return teamsAsking;
}

// Woken when the server says a team started or one was proposed (bells.js), so a quiet desk can
// ask seldom and still show a new team at once.
const wakers = new Set();
export function teamsChanged() {
  teamsAt = 0;
  for (const wake of wakers) wake();
}

/** `quiet()`: nothing of this kind to show — then once every 15 s, not every 3. */
function keepAsking(node, refresh, quiet = () => false) {
  let away = 0;
  let skipped = 0;
  const wake = () => { skipped = 0; if (node.isConnected) refresh(); };
  wakers.add(wake);
  const timer = setInterval(() => {
    if (!node.isConnected) { if (++away > 400) { clearInterval(timer); wakers.delete(wake); } return; }
    away = 0;
    if (quiet() && ++skipped < 5) return;
    skipped = 0;
    if (!document.hidden && document.contains(node) && node.closest('#view')) refresh();
  }, 3000);
  requestAnimationFrame(refresh);
}

/** The teams of this desk, one line each over it. The graph is in the team's window (Graph). */
export function teamStrip({ wsId, openLog, openTeam }) {
  const strip = el('div', { className: 'teamstrip', hidden: true });
  let busy = false;
  let drawnSig = '';
  // After something was done to a team: from the server, not from the round's copy.
  const afresh = () => { teamsAt = 0; drawnSig = ''; return refresh(); };
  const refresh = async () => {
    if (busy || !strip.isConnected) return;
    busy = true;
    try {
      const said = await teamsNow();
      const mineOnes = (said.teams || []).filter((team) => String(team.ws) === String(wsId()));
      // Redrawn only when it changed: a strip rebuilt every round costs a style pass for nothing.
      const sig = JSON.stringify([mineOnes, said.proposals || []]);
      if (sig === drawnSig) { busy = false; return; }
      drawnSig = sig;
      // A team an agent proposed stays in sight until it is started or dismissed: its bell is a
      // toast of six seconds, and the folder it is in may be nowhere near this desk.
      const offered = (said.proposals || []).map((p) => el('div', { className: 'teamline teamproposal' }, [
        icon('layers'),
        el('span', { className: 'teamname', textContent: t('{who} proposes a team: {name}', { who: p.by || t('an agent'), name: p.name }) }),
        el('span', { className: 'meta', textContent: p.error ? p.error : p.summary || p.folder, title: p.folder }),
        el('button', { className: 'ghost', type: 'button', textContent: t('Open'), onclick: () => openProposedTeam(p.folder) }),
        el('button', { className: 'ghost', type: 'button', textContent: t('Dismiss'), title: t('Its team.yaml stays in the folder'), onclick: async () => {
          try { await delJSON(`/api/teams/proposals?folder=${encodeURIComponent(p.folder)}`); } catch (e) { toast(e.message, true); }
          afresh();
        } }),
      ]));
      // An agent's request for your OK is a card in the corner (askcards.js), on every screen.
      strip.replaceChildren(...offered, ...mineOnes.flatMap((team) => drawTeam(team, { refresh: afresh, openLog, openTeam })));
      strip.hidden = !mineOnes.length && !offered.length;
    } catch { /* asked again in a moment */ }
    busy = false;
  };
  strip.refresh = afresh;
  keepAsking(strip, refresh, () => strip.hidden);
  return strip;
}

/** A team in a window of the desk: its line, its graph large and live, and its story. Moved,
 *  resized and tiled like any other window — a strip over the desk could only be squeezed. */
export function attachTeam(host, spec, setLabel, { openLog }) {
  const box = el('div', { className: 'teamwin' });
  host.replaceChildren(box);
  // The turns as a conversation (turnchat.js): made once and moved back in after every redraw, so
  // what is open in it and where it is scrolled survive the team's line changing.
  const talk = teamChat(spec.id);
  let chat = true;
  let story = true;
  let goal = false;
  let busy = false;
  let drawn = '';
  const refresh = async (force = false) => {
    if (busy) return;
    busy = true;
    if (force) teamsAt = 0;          // after a press: the server's answer, not the round's copy
    try {
      const said = await teamsNow();
      const team = (said.teams || []).find((x) => x.id === spec.id);
      // Drawn again only when something changed — the team, or an agent's working/waiting —
      // and where you had scrolled to is kept: redrawn every three seconds, the story you were
      // reading jumped back to the top each time.
      const states = team ? team.nodes.map((n) => agentStates.get(n.session)?.state || '').join() : '';
      const now = JSON.stringify([team, story, goal, chat, states]);
      if (force || now !== drawn) {
        drawn = now;
        const keep = [chat ? null : box.scrollTop, box.querySelector('.teamchain')?.scrollLeft || 0, box.querySelector('.teamstory')?.scrollTop || 0];
        if (!team) {
          box.replaceChildren(el('p', { className: 'meta', textContent: t('this team has been forgotten — close the window') }));
        } else {
          setLabel?.(team.name, team.goal);
          box.replaceChildren(...drawTeam(team, { graph: chat ? 'small' : 'large', story, goal, chat, refresh: () => refresh(true), openLog,
            toggleStory: () => { story = !story; refresh(true); },
            toggleGoal: () => { goal = !goal; refresh(true); },
            toggleChat: () => { chat = !chat; refresh(true); } }));
          if (chat) { box.append(talk); talk.refresh(); }
        }
        if (keep[0] !== null) box.scrollTop = keep[0];
        const chain = box.querySelector('.teamchain');
        if (chain) chain.scrollLeft = keep[1];
        const told = box.querySelector('.teamstory');
        if (told) told.scrollTop = keep[2];
      }
    } catch { /* asked again in a moment */ }
    busy = false;
  };
  keepAsking(box, refresh);
  return { relayout: () => {}, dispose: () => talk.stop() };
}
