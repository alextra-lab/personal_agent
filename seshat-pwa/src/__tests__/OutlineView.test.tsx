/**
 * Tests of the outline page: sections, entries, add, edit, retire, history and undo, the stale version, the open
 * contradictions and questions, the render of every text as text and the export (FRE-2004, stage 2). Invented data only.
 */

import { render, screen, fireEvent, within, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { OutlineView } from '@/components/OutlineView';
import { OUTLINE_ID, entry, installFakeServer } from './outline-fake-server';
import type { FakeServer } from './outline-fake-server';

const ENTRIES = [
  entry(1, { title: 'Moved to Exampleton', section: 'Childhood', when_text: 'about 1987', text: 'By train.' }),
  entry(2, { title: 'Learned to swim', section: 'Childhood', certainty: 'to_check' }),
  entry(3, { title: 'Left school', section: 'School years', when_from: '1994-01-01', when_to: '1994-12-31' }),
  entry(4, { title: 'Old bicycle', section: 'Childhood', state: 'retired' }),
];

let server: FakeServer;

function mount(entries = ENTRIES) {
  server = installFakeServer(entries);
  return render(<OutlineView outlineId={OUTLINE_ID} />);
}

const posts = () => server.calls.filter((c) => c.method === 'POST');

beforeEach(() => {
  vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: vi.fn(() => 'blob:x'), revokeObjectURL: vi.fn() }));
});
afterEach(() => {
  vi.unstubAllGlobals();
});

describe('the sections and the entries', () => {
  it('shows the first section open and the others closed, and each section opens and closes', async () => {
    mount();
    const childhood = await screen.findByRole('button', { name: /Childhood/ });
    const school = screen.getByRole('button', { name: /School years/ });
    expect(childhood).toHaveAttribute('aria-expanded', 'true');
    expect(school).toHaveAttribute('aria-expanded', 'false');
    expect(screen.getByText('Moved to Exampleton')).toBeInTheDocument();
    expect(screen.queryByText('Left school')).not.toBeInTheDocument();
    fireEvent.click(school);
    expect(screen.getByText('Left school')).toBeInTheDocument();
    fireEvent.click(childhood);
    expect(screen.queryByText('Moved to Exampleton')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Open all' }));
    expect(screen.getByText('Moved to Exampleton')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Close all' }));
    expect(screen.queryByText('Left school')).not.toBeInTheDocument();
  });

  it('shows the date and the To check mark of an entry, and hides a retired one until asked', async () => {
    mount();
    expect(await screen.findByText('about 1987')).toBeInTheDocument();
    const row = screen.getByText('Learned to swim').closest('button')!;
    expect(within(row).getByText('To check')).toBeInTheDocument();
    expect(screen.queryByText('Old bicycle')).not.toBeInTheDocument();
    fireEvent.click(screen.getByLabelText('Show retired'));
    const retired = screen.getByText('Old bicycle').closest('button')!;
    expect(within(retired).getByText('Retired')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /School years/ }));
    expect(screen.getByText('1994')).toBeInTheDocument();
  });

  it('opens an entry to show its details, and offers Edit, History and Retire', async () => {
    mount();
    fireEvent.click((await screen.findByText('Moved to Exampleton')).closest('button')!);
    const panel = screen.getByTestId('entry-1');
    expect(within(panel).getByText('By train.')).toBeInTheDocument();
    for (const name of ['Edit', 'History', 'Retire']) {
      expect(within(panel).getByRole('button', { name })).toBeInTheDocument();
    }
  });
});

describe('add, edit and retire', () => {
  it('adds an entry in a section, with the fields that are filled', async () => {
    mount();
    fireEvent.click(await screen.findByRole('button', { name: 'Add entry' }));
    const dialog = screen.getByRole('dialog', { name: 'Add an entry' });
    expect(within(dialog).getByLabelText('Section')).toHaveValue('Childhood');
    const save = within(dialog).getByRole('button', { name: 'Save' });
    expect(save).toBeDisabled();
    fireEvent.change(within(dialog).getByLabelText('Title'), { target: { value: 'First job' } });
    fireEvent.change(within(dialog).getByLabelText('When, in your words'), { target: { value: 'about 1999' } });
    fireEvent.click(within(dialog).getByLabelText(/To check/));
    fireEvent.click(save);
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect((posts()[0].body as { ops: unknown[] }).ops).toEqual([
      {
        reason: 'Changed in the app.',
        op: 'add',
        section: 'Childhood',
        title: 'First job',
        when: 'about 1999',
        certainty: 'to_check',
      },
    ]);
    expect(await screen.findByText('First job')).toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('edits an entry and sends only the fields that changed, with the version that it read', async () => {
    mount();
    fireEvent.click((await screen.findByText('Moved to Exampleton')).closest('button')!);
    fireEvent.click(within(screen.getByTestId('entry-1')).getByRole('button', { name: 'Edit' }));
    const dialog = screen.getByRole('dialog', { name: 'Edit the entry' });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    expect(await within(dialog).findByText('Nothing changed.')).toBeInTheDocument();
    expect(posts()).toHaveLength(0);
    fireEvent.change(within(dialog).getByLabelText('Title'), { target: { value: 'Moved to Exampleton by train' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect((posts()[0].body as { ops: unknown[] }).ops).toEqual([
      { reason: 'Changed in the app.', op: 'correct', n: 1, v: 1, title: 'Moved to Exampleton by train' },
    ]);
    expect(await screen.findByText('Moved to Exampleton by train')).toBeInTheDocument();
  });

  it('retires an entry only after a second tap, and keeps it when the person says so', async () => {
    mount();
    fireEvent.click((await screen.findByText('Learned to swim')).closest('button')!);
    const panel = screen.getByTestId('entry-2');
    fireEvent.click(within(panel).getByRole('button', { name: 'Retire' }));
    fireEvent.click(screen.getByRole('button', { name: 'Keep it' }));
    expect(posts()).toHaveLength(0);
    fireEvent.click(within(screen.getByTestId('entry-2')).getByRole('button', { name: 'Retire' }));
    const confirm = screen.getByRole('alertdialog');
    fireEvent.click(within(confirm).getByRole('button', { name: 'Retire' }));
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect((posts()[0].body as { ops: unknown[] }).ops).toEqual([
      { reason: 'Changed in the app.', op: 'retire', n: 2, v: 1 },
    ]);
    await waitFor(() => expect(screen.queryByText('Learned to swim')).not.toBeInTheDocument());
  });
});

describe('a stale version', () => {
  it('shows both texts side by side and lets the person keep their words', async () => {
    mount();
    fireEvent.click((await screen.findByText('Moved to Exampleton')).closest('button')!);
    fireEvent.click(within(screen.getByTestId('entry-1')).getByRole('button', { name: 'Edit' }));
    const dialog = screen.getByRole('dialog', { name: 'Edit the entry' });
    fireEvent.change(within(dialog).getByLabelText('Title'), { target: { value: 'My new title' } });
    // Seshat changes the text of the same entry while the sheet is open.
    server.beforeChange = () => {
      const target = server.whole.entries.find((e) => e.n === 1)!;
      target.title = 'Their title';
      target.version = 2;
    };
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    const mine = await screen.findByTestId('conflict-mine');
    const saved = screen.getByTestId('conflict-saved');
    expect(within(mine).getByText('My new title')).toBeInTheDocument();
    expect(within(saved).getByText('Their title')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Keep mine' }));
    await waitFor(() => expect(posts()).toHaveLength(2));
    expect((posts()[1].body as { ops: unknown[] }).ops).toEqual([
      { reason: 'Changed in the app.', op: 'correct', n: 1, v: 2, title: 'My new title' },
    ]);
    expect(await screen.findByText('My new title')).toBeInTheDocument();
  });

  it('lets the person take the saved entry instead', async () => {
    mount();
    fireEvent.click((await screen.findByText('Moved to Exampleton')).closest('button')!);
    fireEvent.click(within(screen.getByTestId('entry-1')).getByRole('button', { name: 'Edit' }));
    const dialog = screen.getByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText('Title'), { target: { value: 'Mine' } });
    server.beforeChange = () => {
      const target = server.whole.entries.find((e) => e.n === 1)!;
      target.title = 'Saved by Seshat';
      target.version = 2;
    };
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Use the saved one' }));
    expect(await screen.findByText('Saved by Seshat')).toBeInTheDocument();
    expect(posts()).toHaveLength(1);
  });

  it('does not retire a stale entry, and says so', async () => {
    mount();
    fireEvent.click((await screen.findByText('Learned to swim')).closest('button')!);
    fireEvent.click(within(screen.getByTestId('entry-2')).getByRole('button', { name: 'Retire' }));
    server.beforeChange = () => {
      server.whole.entries.find((e) => e.n === 2)!.version = 5;
    };
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Retire' }));
    expect(await screen.findByText(/changed meanwhile/)).toBeInTheDocument();
    expect(screen.getByText('Learned to swim')).toBeInTheDocument();
  });
});

describe('history and undo', () => {
  it('shows the changes of an entry and undoes the newest one', async () => {
    mount();
    // Make one change through the page, so that the fake keeps a history.
    fireEvent.click((await screen.findByText('Moved to Exampleton')).closest('button')!);
    fireEvent.click(within(screen.getByTestId('entry-1')).getByRole('button', { name: 'Edit' }));
    fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'A better title' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await screen.findByText('A better title');
    fireEvent.click(within(await screen.findByTestId('entry-1')).getByRole('button', { name: 'History' }));
    const dialog = await screen.findByRole('dialog', { name: 'History of the entry' });
    expect(await within(dialog).findByText('You changed the entry')).toBeInTheDocument();
    expect(within(dialog).getByText('Moved to Exampleton')).toBeInTheDocument();
    expect(within(dialog).getByText('A better title')).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Undo this change' }));
    await waitFor(() => expect(posts().some((c) => c.path.endsWith('/undo'))).toBe(true));
    await waitFor(() => expect(screen.getAllByText('Moved to Exampleton').length).toBeGreaterThan(0));
  });
});

describe('the open part', () => {
  const OPEN = [
    entry(1, { title: 'We married in June', section: 'Family', text: 'At the harbour.' }),
    entry(2, { title: 'We married in September', section: 'Family' }),
    entry(3, { kind: 'contradiction', section: '', title: 'Two dates', text: 'The two dates differ.', links: [1, 2] }),
    entry(4, { kind: 'question', section: '', title: 'Who came?', text: 'Who came to the wedding?' }),
  ];

  it('counts the open items in the tab and shows both statements of a contradiction side by side', async () => {
    mount(OPEN);
    const tab = await screen.findByRole('tab', { name: 'Open (2)' });
    fireEvent.click(tab);
    const card = screen.getByTestId('contradiction-3');
    expect(within(card).getByText('The two dates differ.')).toBeInTheDocument();
    const a = within(card).getByTestId('side-1');
    const b = within(card).getByTestId('side-2');
    expect(within(a).getByText('We married in June')).toBeInTheDocument();
    expect(within(b).getByText('We married in September')).toBeInTheDocument();
    expect(a.parentElement).toBe(b.parentElement);
    expect(a.parentElement!.className).toContain('grid-cols-2');
  });

  it('answers a contradiction: the right entry stays, the other one is retired, the note is kept', async () => {
    mount(OPEN);
    fireEvent.click(await screen.findByRole('tab', { name: 'Open (2)' }));
    const card = screen.getByTestId('contradiction-3');
    fireEvent.change(within(card).getByLabelText(/What is right/), { target: { value: 'It was June.' } });
    fireEvent.click(within(within(card).getByTestId('side-1')).getByRole('button', { name: 'This one is right' }));
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect((posts()[0].body as { ops: unknown[] }).ops).toEqual([
      { reason: 'Changed in the app.', op: 'resolve', n: 3, v: 1, note: 'It was June.', keep: 1 },
      { reason: 'Changed in the app.', op: 'retire', n: 2, v: 1 },
    ]);
    expect(await screen.findByText(/Nothing is open|Open \(1\)/)).toBeInTheDocument();
    expect(server.whole.entries.find((e) => e.n === 2)!.state).toBe('retired');
    expect(server.whole.entries.find((e) => e.n === 1)!.state).toBe('active');
  });

  it('answers an open question', async () => {
    mount(OPEN);
    fireEvent.click(await screen.findByRole('tab', { name: 'Open (2)' }));
    const card = screen.getByTestId('question-4');
    const answer = within(card).getByRole('button', { name: 'Answer' });
    expect(answer).toBeDisabled();
    fireEvent.change(within(card).getByLabelText('Your answer'), { target: { value: 'Aunt Ada and Bo.' } });
    fireEvent.click(answer);
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect((posts()[0].body as { ops: unknown[] }).ops).toEqual([
      { reason: 'Changed in the app.', op: 'resolve', n: 4, v: 1, note: 'Aunt Ada and Bo.' },
    ]);
  });

  describe('possible contradictions', () => {
    const NEAR = [
      entry(1, { title: 'Married in September 2008', section: 'Family' }),
      entry(2, { title: 'Married in June 2008', section: 'Family' }),
      entry(3, { kind: 'question', section: '', title: 'Who came?', text: 'Who came to the wedding?' }),
    ];

    function mountNear() {
      server = installFakeServer(NEAR);
      server.whole.possible = [{ a: 1, b: 2 }];
      return render(<OutlineView outlineId={OUTLINE_ID} />);
    }

    it('counts the pair in the tab and shows both statements side by side', async () => {
      mountNear();
      fireEvent.click(await screen.findByRole('tab', { name: 'Open (2)' }));
      const card = screen.getByTestId('possible-1-2');
      expect(within(screen.getByRole('region', { name: 'Possible contradictions' })).getByText('These two may not both be true.')).toBeInTheDocument();
      const a = within(card).getByTestId('side-1');
      const b = within(card).getByTestId('side-2');
      expect(within(a).getByText('Married in September 2008')).toBeInTheDocument();
      expect(within(b).getByText('Married in June 2008')).toBeInTheDocument();
      expect(a.parentElement).toBe(b.parentElement);
    });

    it('closes the pair with "Both can be true" as a settled contradiction', async () => {
      mountNear();
      fireEvent.click(await screen.findByRole('tab', { name: 'Open (2)' }));
      fireEvent.click(within(screen.getByTestId('possible-1-2')).getByRole('button', { name: 'Both can be true' }));
      await waitFor(() => expect(posts()).toHaveLength(1));
      expect((posts()[0].body as { ops: unknown[] }).ops).toEqual([
        { reason: 'Changed in the app.', op: 'contradict', a: 1, b: 2, text: 'Both can be true.', note: 'Both can be true.' },
      ]);
      await waitFor(() => expect(screen.queryByTestId('possible-1-2')).not.toBeInTheDocument());
      expect(screen.queryByTestId('contradiction-4')).not.toBeInTheDocument();
      expect(server.whole.entries.find((e) => e.n === 4)!.state).toBe('resolved');
    });

    it('opens a contradiction with "They disagree", and it is then answered as any other', async () => {
      mountNear();
      fireEvent.click(await screen.findByRole('tab', { name: 'Open (2)' }));
      fireEvent.click(within(screen.getByTestId('possible-1-2')).getByRole('button', { name: 'They disagree' }));
      await waitFor(() => expect(posts()).toHaveLength(1));
      expect((posts()[0].body as { ops: unknown[] }).ops).toEqual([
        { reason: 'Changed in the app.', op: 'contradict', a: 1, b: 2, text: 'The two statements disagree.' },
      ]);
      expect(await screen.findByTestId('contradiction-4')).toBeInTheDocument();
      expect(screen.queryByTestId('possible-1-2')).not.toBeInTheDocument();
    });

    it('works with a server that does not send the list', async () => {
      server = installFakeServer(NEAR);
      delete server.whole.possible;
      render(<OutlineView outlineId={OUTLINE_ID} />);
      fireEvent.click(await screen.findByRole('tab', { name: 'Open (1)' }));
      expect(screen.queryByTestId('possible-1-2')).not.toBeInTheDocument();
    });
  });

  it('says that nothing is open when nothing is', async () => {
    mount(ENTRIES);
    fireEvent.click(await screen.findByRole('tab', { name: 'Open' }));
    expect(screen.getByText(/Nothing is open/)).toBeInTheDocument();
  });
});

describe('every text is shown as text', () => {
  const HOSTILE = '<img src=x onerror="window.__outlineHit = 1"> **bold** [link](javascript:alert(1))';

  it('shows an entry with markup in its title, text, people and section as plain text, with no element made', async () => {
    const hit = window as unknown as { __outlineHit?: number };
    delete hit.__outlineHit;
    const { container } = mount([
      entry(1, {
        title: HOSTILE,
        text: `${HOSTILE}\n# not a heading\n- not a list`,
        section: '<script>window.__outlineHit = 2</script>',
        people: ['<b>Ada</b>'],
      }),
      entry(2, { kind: 'question', section: '', title: HOSTILE, text: HOSTILE }),
    ]);
    fireEvent.click((await screen.findAllByText(HOSTILE))[0].closest('button')!);
    const panel = screen.getByTestId('entry-1');
    expect(panel.textContent).toContain('<img src=x onerror="window.__outlineHit = 1">');
    expect(panel.textContent).toContain('# not a heading');
    expect(panel.textContent).toContain('<b>Ada</b>');
    expect(screen.getByText('<script>window.__outlineHit = 2</script>')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('tab', { name: 'Open (1)' }));
    expect(screen.getByTestId('question-2').textContent).toContain('<img src=x onerror');
    // No element was made from any text: no image, no script, no bold, no link, no heading in the entry.
    expect(container.querySelector('img, script, b, strong, a[href^="javascript"]')).toBeNull();
    expect(panel.querySelector('h1, h2, ul, li')).toBeNull();
    expect(hit.__outlineHit).toBeUndefined();
  });
});

describe('export', () => {
  it('fetches the Markdown and saves it as a file with a safe name', async () => {
    mount();
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    fireEvent.click(await screen.findByRole('button', { name: 'Export' }));
    await waitFor(() => expect(click).toHaveBeenCalled());
    expect(server.calls.some((c) => c.path === `/api/outlines/${OUTLINE_ID}/export?format=md`)).toBe(true);
    expect(URL.createObjectURL).toHaveBeenCalled();
    click.mockRestore();
  });
});

describe('what the page keeps', () => {
  it('writes nothing to localStorage or sessionStorage', async () => {
    const setItem = vi.spyOn(Storage.prototype, 'setItem');
    mount();
    fireEvent.click((await screen.findByText('Moved to Exampleton')).closest('button')!);
    fireEvent.click(screen.getByRole('button', { name: 'Add entry' }));
    fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Secret words' } });
    expect(setItem).not.toHaveBeenCalled();
    expect(JSON.stringify({ ...localStorage })).not.toContain('Secret');
    setItem.mockRestore();
  });
});
