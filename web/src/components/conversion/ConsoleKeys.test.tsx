import { QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { queryClient } from "@/lib/queries";
import type { KeyStatus, KeysFolder } from "@/lib/types";
import { ConsoleKeys } from "./ConsoleKeys";

const NONE: KeyStatus = {
  boot9: false,
  seeddb: null,
  prod_keys: null,
  wiiu_common_key: false,
  wiiu_keys: null,
};

const KEYS_FOLDER: KeysFolder = { name: "keys", present: true, keys: 516 };

/** A file's text (jsdom's File has no text()). */
function readText(blob: Blob): Promise<string> {
  return new Promise((resolve) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.readAsText(blob);
  });
}

function renderKeys(
  status: KeyStatus,
  after: KeyStatus,
  {
    label = "3ds",
    kinds = ["boot9", "seeddb"],
    keysFolder = null,
  }: { label?: string; kinds?: string[]; keysFolder?: KeysFolder | null } = {},
) {
  const calls: { url: string; init?: RequestInit }[] = [];
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    calls.push({ url, init });
    const body = url.endsWith("/keys") ? status : after;
    return new Response(JSON.stringify(body), { status: 200 });
  });
  queryClient.clear();
  render(
    <QueryClientProvider client={queryClient}>
      <ConsoleKeys label={label} kinds={kinds} keysFolder={keysFolder} />
    </QueryClientProvider>,
  );
  return calls;
}

test("says what is missing and uploads boot9 from a file", async () => {
  const calls = renderKeys({ ...NONE, boot9: false }, { ...NONE, boot9: true });
  expect(await screen.findByText(/· missing/)).toBeInTheDocument();
  expect(screen.getByText(/· not added/)).toBeInTheDocument();
  const file = new File([new Uint8Array(4)], "boot9.bin");
  await userEvent.upload(screen.getByLabelText("boot9 file"), file);
  const sent = calls.find((c) => c.url.endsWith("/keys/boot9"));
  expect(sent?.init?.method).toBe("POST");
  expect(sent?.init?.body instanceof FormData && sent.init.body.get("file")).toBeInstanceOf(File);
  expect(await screen.findByText(/· added/)).toBeInTheDocument();
});

test("stored keys show the seed count and can be removed", async () => {
  const calls = renderKeys({ ...NONE, boot9: true, seeddb: 1861 }, { ...NONE, boot9: true });
  expect(await screen.findByText(/1,861 seeds/)).toBeInTheDocument();
  const removes = screen.getAllByRole("button", { name: "Remove" });
  await userEvent.click(removes[1]);
  expect(calls.some((c) => c.url.endsWith("/keys/seeddb") && c.init?.method === "DELETE")).toBe(
    true,
  );
  expect(await screen.findByText(/· not added/)).toBeInTheDocument();
});

test("a Wii U set offers its two keys and exports its disc keys as keys.txt, never a 3DS key", async () => {
  const calls = renderKeys(
    { ...NONE, wiiu_keys: 2 },
    { ...NONE, wiiu_common_key: true, wiiu_keys: 2 },
    { label: "wiiu", kinds: ["wiiu_common_key", "wiiu_keys"], keysFolder: KEYS_FOLDER },
  );
  expect(await screen.findByText(/2 keys/)).toBeInTheDocument();
  expect(screen.queryByText("boot9")).not.toBeInTheDocument();
  expect(screen.getByTestId("keys-folder")).toHaveTextContent(
    "From the keys/ subfolder · 516 disc keys found",
  );
  const link = screen.getByRole("link", { name: "Export as keys.txt" });
  expect(link.getAttribute("href")).toBe("/api/folders/wiiu/wiiu-keys.txt");
  expect(link.getAttribute("download")).toBe("keys.txt");
  const file = new File([new Uint8Array(16)], "common.bin");
  await userEvent.upload(screen.getByLabelText("Wii U common key file"), file);
  expect(calls.some((c) => c.url.endsWith("/keys/wiiu_common_key"))).toBe(true);
  expect(await screen.findByText(/· added/)).toBeInTheDocument();
});

test("the Wii U common key can be pasted, is sent as the upload and cleared after", async () => {
  const key = "0123456789abcdef0123456789abcdef";
  const calls = renderKeys(
    NONE,
    { ...NONE, wiiu_common_key: true },
    { label: "wiiu", kinds: ["wiiu_common_key", "wiiu_keys"], keysFolder: KEYS_FOLDER },
  );
  const field = await screen.findByLabelText("Wii U common key text");
  expect(field).toHaveAttribute("type", "password");
  expect(field).toHaveAttribute("placeholder", "Paste the key (32 hex characters)");
  await userEvent.type(field, key);
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  const sent = calls.find((c) => c.url.endsWith("/keys/wiiu_common_key"));
  expect(sent?.init?.method).toBe("POST");
  const file = sent?.init?.body instanceof FormData ? sent.init.body.get("file") : null;
  expect(file).toBeInstanceOf(File);
  expect(await readText(file as File)).toBe(key);
  expect(await screen.findByText(/· added/)).toBeInTheDocument();
  expect(field).toHaveValue("");
  // Only the common key has the field: keys.txt and the 3DS keys stay file-only.
  expect(screen.getAllByRole("button", { name: "Save" })).toHaveLength(1);
  expect(screen.queryByLabelText("keys.txt text")).not.toBeInTheDocument();
});

test("3DS keys have no paste field and no Game keys section", async () => {
  renderKeys(NONE, NONE);
  expect(await screen.findByLabelText("boot9 file")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument();
  expect(screen.queryByPlaceholderText(/Paste/)).not.toBeInTheDocument();
  expect(screen.queryByRole("heading", { name: "Game keys" })).not.toBeInTheDocument();
  expect(screen.queryByTestId("game-keys")).not.toBeInTheDocument();
});

test("a Wii U set lists its keys subfolder and keys.txt under Game keys, one line each", async () => {
  const calls = renderKeys(
    NONE,
    { ...NONE, wiiu_keys: 3 },
    { label: "wiiu", kinds: ["wiiu_common_key", "wiiu_keys"], keysFolder: KEYS_FOLDER },
  );
  await screen.findByLabelText("keys.txt file");
  const section = screen.getByTestId("game-keys");
  const heading = within(section).getByRole("heading", { name: "Game keys" });
  const lines = within(section).getAllByRole("listitem");
  expect(lines).toHaveLength(2);
  // The heading comes first, then the subfolder line, then keys.txt.
  expect(heading.compareDocumentPosition(lines[0]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(within(lines[0]).getByTestId("keys-folder")).toHaveTextContent(
    "From the keys/ subfolder · 516 disc keys found",
  );
  // The export sits on the subfolder's line, right of its text.
  const link = within(lines[0]).getByRole("link", { name: "Export as keys.txt" });
  expect(link.getAttribute("href")).toBe("/api/folders/wiiu/wiiu-keys.txt");
  expect(link.getAttribute("download")).toBe("keys.txt");
  expect(lines[1]).toHaveTextContent("From an uploaded keys.txt · none uploaded (optional)");
  // The format help is the line's hover text, not on the line.
  expect(lines[1]).not.toHaveTextContent("one disc key per line");
  expect(within(lines[1]).getByText(/From an uploaded keys\.txt/)).toHaveAttribute(
    "title",
    "Cemu's keys.txt format, one disc key per line. Only used for discs without a key file in keys/.",
  );
  // The common key stays in the console keys above, outside the section.
  expect(within(section).queryByLabelText("Wii U common key file")).not.toBeInTheDocument();
  expect(screen.getByLabelText("Wii U common key file")).toBeInTheDocument();
  expect(within(lines[1]).queryByRole("button", { name: "Add" })).not.toBeInTheDocument();
  await userEvent.click(within(lines[1]).getByRole("button", { name: "Upload" }));
  const file = new File(["0123456789abcdef0123456789abcdef"], "keys.txt");
  await userEvent.upload(within(lines[1]).getByLabelText("keys.txt file"), file);
  const sent = calls.find((c) => c.url.endsWith("/keys/wiiu_keys"));
  expect(sent?.init?.method).toBe("POST");
  expect(await within(section).findByText(/· 3 keys/)).toBeInTheDocument();
  expect(within(section).getByRole("button", { name: "Replace" })).toBeInTheDocument();
});

test("a set without its keys subfolder says how to make it, with no export", async () => {
  renderKeys(NONE, NONE, {
    label: "wiiu",
    kinds: ["wiiu_common_key", "wiiu_keys"],
    keysFolder: { name: "keys", present: false, keys: 0 },
  });
  expect(await screen.findByTestId("keys-folder")).toHaveTextContent(
    "From the keys/ subfolder · folder not found: create it and put each disc's zipped key there, named like the disc",
  );
  expect(screen.queryByRole("link", { name: "Export as keys.txt" })).not.toBeInTheDocument();
});
