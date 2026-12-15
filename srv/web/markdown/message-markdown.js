import {baseKeymap, lift, setBlockType, toggleMark, wrapIn} from "prosemirror-commands";
import {history, redo, undo} from "prosemirror-history";
import {
    InputRule, inputRules, textblockTypeInputRule, undoInputRule, wrappingInputRule,
} from "prosemirror-inputrules";
import {keymap} from "prosemirror-keymap";
import {
    defaultMarkdownParser, defaultMarkdownSerializer, MarkdownParser, MarkdownSerializer, schema as markdownSchema,
} from "prosemirror-markdown";
import {Schema, Slice} from "prosemirror-model";
import {liftListItem, sinkListItem, splitListItem, wrapInList} from "prosemirror-schema-list";
import {EditorState} from "prosemirror-state";
import {EditorView} from "prosemirror-view";

const schema = new Schema({
    nodes: markdownSchema.spec.nodes.addBefore("hard_break", "soft_break", {
        inline: true,
        group: "inline",
        selectable: false,
        toDOM: () => ["br"],
    }),
    marks: markdownSchema.spec.marks,
});
const {nodes, marks} = schema;

const variable = /\$\{[A-Za-z0-9_+\-]+(?::[^{}\n]*)?\}/y;
const tokenizer = defaultMarkdownParser.tokenizer;
tokenizer.inline.ruler.before("escape", "paging_variable", (state, silent) => {
    variable.lastIndex = state.pos;
    const match = variable.exec(state.src);
    if (!match || match.index !== state.pos || variable.lastIndex > state.posMax) return false;
    if (!silent) state.pending += match[0];
    state.pos = variable.lastIndex;
    return true;
});
const parser = new MarkdownParser(schema, tokenizer, {
    ...defaultMarkdownParser.tokens,
    softbreak: {node: "soft_break"},
});
const serializer = new MarkdownSerializer({
    ...defaultMarkdownSerializer.nodes,
    soft_break: state => state.text("\n", false),
    text(state, node) {
        let offset = 0;
        for (const match of node.text.matchAll(new RegExp(variable.source, "g"))) {
            state.text(node.text.slice(offset, match.index), !state.inAutolink);
            state.text(match[0], false);
            offset = match.index + match[0].length;
        }
        state.text(node.text.slice(offset), !state.inAutolink);
    },
}, defaultMarkdownSerializer.marks, {escapeExtraCharacters: /[&<]/g});

function inlineRule(pattern, ...types) {
    return new InputRule(pattern, (state, match, start, end) => {
        const previousMarks = state.storedMarks || state.selection.$from.marks();
        const textMarks = types.reduce((set, type) => type.create().addToSet(set), previousMarks);
        const text = schema.text(match[2], textMarks);
        return state.tr.replaceWith(start + match[1].length, end, text).setStoredMarks(previousMarks);
    }, {inCodeMark: false});
}

function editorPlugins() {
    return [
        history(),
        inputRules({rules: [
            wrappingInputRule(/^> $/, nodes.blockquote),
            wrappingInputRule(/^\s*([-+*]) $/, nodes.bullet_list),
            wrappingInputRule(/^(\d+)\. $/, nodes.ordered_list,
                match => ({order: Number(match[1])}),
                (match, list) => list.attrs.order + list.childCount === Number(match[1])),
            textblockTypeInputRule(/^(#{1,6}) $/, nodes.heading, match => ({level: match[1].length})),
            textblockTypeInputRule(/^```([\w-]*) $/, nodes.code_block, match => ({params: match[1]})),
            inlineRule(/(^|[^*\\])\*\*\*([^*\n]+)\*\*\*$/, marks.strong, marks.em),
            inlineRule(/(^|[^*\\])\*\*([^*\n]+)\*\*$/, marks.strong),
            inlineRule(/(^|[^_\\])__([^_\n]+)__$/, marks.strong),
            inlineRule(/(^|[^*\\])\*([^*\s][^*\n]*)\*$/, marks.em),
            inlineRule(/(^|[^\w_\\])_([^_\s][^_\n]*)_$/, marks.em),
            inlineRule(/(^|[^`\\])`([^`\n]+)`$/, marks.code),
        ]}),
        keymap({
            "Mod-z": undo,
            "Shift-Mod-z": redo,
            "Mod-y": redo,
            "Mod-b": toggleMark(marks.strong),
            "Mod-i": toggleMark(marks.em),
            Backspace: undoInputRule,
            Enter: splitListItem(nodes.list_item),
            Tab: sinkListItem(nodes.list_item),
            "Shift-Tab": liftListItem(nodes.list_item),
            "Shift-Enter": (state, dispatch) => {
                if (!state.selection.$from.parent.inlineContent || state.selection.$from.parent.type.spec.code) return false;
                dispatch(state.tr.replaceSelectionWith(nodes.hard_break.create()).scrollIntoView());
                return true;
            },
        }),
        keymap(baseKeymap),
    ];
}

const buttons = [
    ["bold", "Bold", toggleMark(marks.strong), marks.strong],
    ["italic", "Italic", toggleMark(marks.em), marks.em],
    ["heading", "Heading", setBlockType(nodes.heading, {level: 2}), nodes.heading, setBlockType(nodes.paragraph)],
    ["list-ul", "Bulleted list", wrapInList(nodes.bullet_list), nodes.bullet_list, liftListItem(nodes.list_item)],
    ["list-ol", "Numbered list", wrapInList(nodes.ordered_list), nodes.ordered_list, liftListItem(nodes.list_item)],
    ["quote-left", "Quote", wrapIn(nodes.blockquote), nodes.blockquote, lift],
    ["code", "Inline code", toggleMark(marks.code), marks.code],
];

function icon(name) {
    const element = document.createElement("i");
    element.className = "fa-solid fa-" + name;
    element.setAttribute("aria-hidden", "true");
    return element;
}

function tool(name, label, action) {
    const button = document.createElement("button");
    button.type = "button";
    button.title = label;
    button.setAttribute("aria-label", label);
    button.append(icon(name));
    button.addEventListener("mousedown", event => event.preventDefault());
    button.addEventListener("click", action);
    return button;
}

function active(state, type) {
    const {$from, from, to, empty} = state.selection;
    if (type.isInSet) {
        return Boolean(empty
            ? type.isInSet(state.storedMarks || $from.marks())
            : state.doc.rangeHasMark(from, to, type));
    }
    for (let depth = $from.depth; depth > 0; depth--) {
        if ($from.node(depth).type === type) return true;
    }
    return false;
}

function mount(source) {
    const editor = document.createElement("div");
    editor.className = "message-markdown-visual markdown-body";
    const bar = document.createElement("div");
    bar.className = "message-markdown-toolbar";
    bar.setAttribute("role", "group");
    bar.setAttribute("aria-label", "Markdown formatting");
    const createState = () => EditorState.create({doc: parser.parse(source.value), plugins: editorPlugins()});
    const view = new EditorView(editor, {
        state: createState(),
        attributes: {role: "textbox", "aria-label": source.labels?.[0]?.textContent.trim() || "Long Message", "aria-multiline": "true"},
        dispatchTransaction(transaction) {
            view.updateState(view.state.apply(transaction));
            if (transaction.docChanged) {
                source.value = serializer.serialize(view.state.doc);
                source.dispatchEvent(new Event("input", {bubbles: true}));
            }
            updateToolbar();
        },
        handleClick(_, _pos, event) {
            if (event.target.closest("a")) event.preventDefault();
            return false;
        },
        handleDrop(_view, _event, _slice, moved) { return !moved; },
        handlePaste(view, event) {
            const text = event.clipboardData?.getData("text/plain");
            if (text === undefined) return false;
            event.preventDefault();
            if (view.state.selection.$from.parent.type.spec.code) {
                view.dispatch(view.state.tr.insertText(text).scrollIntoView());
            } else {
                const content = parser.parse(text).content;
                view.dispatch(view.state.tr.replaceSelection(Slice.maxOpen(content)).scrollIntoView());
            }
            return true;
        },
    });

    const formatting = buttons.map(([name, label, command, type, remove = command]) => {
        const button = tool(name, label, () => {
            const run = active(view.state, type) ? remove : command;
            run(view.state, view.dispatch, view);
            view.focus();
        });
        bar.append(button);
        return {button, command, type, remove};
    });
    const toggle = tool("code", "Show Source", () => setMode(source.hidden, true));
    toggle.className = "message-markdown-toggle";
    bar.append(toggle);

    function updateToolbar() {
        for (const {button, command, type, remove} of formatting) {
            const pressed = active(view.state, type);
            button.disabled = !source.hidden || !(pressed ? remove : command)(view.state);
            button.setAttribute("aria-pressed", String(pressed && source.hidden));
        }
    }

    function setMode(showSource, focus = false) {
        const label = showSource ? "Show Visual" : "Show Source";
        toggle.replaceChildren(icon(showSource ? "eye" : "code"), document.createTextNode(label));
        toggle.setAttribute("aria-label", label);
        toggle.title = label;
        if (!showSource && editor.hidden) view.updateState(createState());
        editor.hidden = showSource;
        source.hidden = !showSource;
        updateToolbar();
        if (focus) showSource ? source.focus() : view.focus();
    }

    source.classList.add("message-markdown-source");
    source.before(bar, editor);
    setMode(false);
    source.form?.addEventListener("reset", () => requestAnimationFrame(() => {
        view.updateState(createState());
        updateToolbar();
    }));
    source.insertMarkdownVariable = snippet => {
        if (!source.hidden) return false;
        view.dispatch(view.state.tr.insertText(snippet).scrollIntoView());
        view.focus();
        return true;
    };
}

document.querySelectorAll("textarea[data-markdown-editor]").forEach(mount);
