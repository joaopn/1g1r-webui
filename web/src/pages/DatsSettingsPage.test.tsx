import { QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { queryClient } from "@/lib/queries";
import type { DatRow, DatVersion, Meta } from "@/lib/types";
import { META } from "@/test/fixtures";
import { DatsSettingsPage } from "./SettingsPages";

const MULTI: Meta = {
  ...META,
  platforms: {
    ...META.platforms,
    wiiu: { ...META.platforms.nes, name: "Wii U", short: "WiiU", wiiu_list: true },
  },
  dat_sources: {
    ...META.dat_sources,
    nointro: {
      label: "No-Intro (DAT-o-MATIC)",
      short_label: "No-Intro",
      identification_only: false,
    },
    redump: { label: "redump.info", short_label: "Redump", identification_only: false },
    nonredump: {
      label: "No-Intro Non-Redump (DAT-o-MATIC)",
      short_label: "Non-Redump",
      identification_only: false,
      side: true,
    },
    psn: {
      label: "No-Intro PSN (libretro-database mirror)",
      short_label: "PSN",
      identification_only: true,
      side: true,
    },
  },
};

const version = (id: number, platform: string, source: string): DatVersion => ({
  id,
  platform,
  source,
  header_name: `${platform} DAT`,
  version: null,
  sha1: `${id}`,
  game_count: 1,
  has_parent_clone: 0,
  matches_platform: 1,
  added_at: "2026-10-20T00:00:00Z",
});

const NONREDUMP_PAGE = "https://datomatic.no-intro.org/index.php?page=download&op=dat&s=168";

const row = (platform: string, versions: DatVersion[]): DatRow => ({
  platform,
  active: versions[0] ?? null,
  order: [],
  own_order: false,
  versions,
  folders: [platform],
  downloads:
    platform === "psp"
      ? [
          {
            source: "psn",
            label: "No-Intro PSN (libretro-database mirror)",
            identification_only: true,
          },
        ]
      : [],
  pages:
    platform === "psx"
      ? [{ source: "nonredump", label: "No-Intro Non-Redump (DAT-o-MATIC)", url: NONREDUMP_PAGE }]
      : [],
  titledb: platform === "switch",
});

function renderPage() {
  const calls: { url: string; init?: RequestInit }[] = [];
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    calls.push({ url, init });
    if (init?.method === "DELETE") {
      return new Response(JSON.stringify({ versions: 3, platforms: ["gb", "nes"] }));
    }
    const body = url.endsWith("/meta")
      ? MULTI
      : url.endsWith("/dats")
        ? [
            row("nes", [version(1, "nes", "nointro"), version(2, "nes", "nointro")]),
            row("gb", [version(3, "gb", "nointro"), version(4, "gb", "libretro")]),
            row("switch", [version(5, "switch", "titledb:US.en")]),
            row("psx", []),
            row("psp", []),
            row("wiiu", []),
            { ...row("snes", []), folders: [] },
          ]
        : url.endsWith("/titledb/files")
          ? ["GB.en", "JP.en", "JP.ja", "US.en"]
          : {};
    return new Response(JSON.stringify(body), { status: 200 });
  });
  queryClient.clear();
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <DatsSettingsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return calls;
}

test("Remove DATs: one button per stored source, each removing it after a confirmation", async () => {
  const calls = renderPage();
  const box = await screen.findByRole("region", { name: "Remove DATs" });
  const buttons = within(box).getAllByRole("button");
  // Redump has no stored DAT: no button.
  expect(buttons.map((b) => b.textContent?.trim())).toEqual([
    "libretro· 1 DAT",
    "No-Intro· 3 DATs",
    "titledb· 1 DAT",
  ]);

  await userEvent.click(buttons[1]);
  const dialog = await screen.findByRole("dialog");
  expect(dialog).toHaveTextContent("Remove every No-Intro (DAT-o-MATIC) DAT?");
  expect(dialog).toHaveTextContent("3 DATs on 2 platforms");
  expect(calls.some((c) => c.init?.method === "DELETE")).toBe(false);

  await userEvent.click(within(dialog).getByRole("button", { name: "Remove 3 DATs" }));
  const removal = calls.find((c) => c.init?.method === "DELETE");
  expect(removal?.url).toMatch(/\/dats\/sources\/nointro$/);
});

test("titledb: a button per featured region file, any other picked from the list", async () => {
  const calls = renderPage();
  const box = await screen.findByTestId("titledb-switch");
  // Only the title-ID platform offers it.
  expect(screen.queryByTestId("titledb-nes")).toBeNull();
  await userEvent.click(within(box).getByRole("button", { name: /JP\.ja/ }));
  expect(calls.some((c) => c.url.endsWith("/dats/switch/titledb?file=JP.ja"))).toBe(true);

  // The list is read from titledb only once it is opened.
  expect(calls.some((c) => c.url.endsWith("/titledb/files"))).toBe(false);
  const select = within(box).getByRole("combobox");
  await userEvent.click(select);
  await within(box).findByRole("option", { name: "JP.en" });
  expect(within(box).queryByRole("option", { name: "US.en" })).toBeNull();
  const download = within(box).getByRole("button", { name: "Download the chosen file" });
  expect(download).toBeDisabled();
  await userEvent.selectOptions(select, "GB.en");
  await userEvent.click(within(box).getByRole("button", { name: "Download GB.en" }));
  expect(calls.some((c) => c.url.endsWith("/dats/switch/titledb?file=GB.en"))).toBe(true);
});

test("Non-Redump: a disc platform links to its DAT-o-MATIC page, beside Upload", async () => {
  renderPage();
  const psx = await screen.findByTestId("dats-psx");
  const link = within(psx).getByRole("link", { name: /Non-Redump/ });
  expect(link).toHaveAttribute("href", NONREDUMP_PAGE);
  expect(link).toHaveAttribute("target", "_blank");
  expect(
    within(screen.getByTestId("dats-nes")).queryByRole("link", { name: /Non-Redump/ }),
  ).toBeNull();
});

test("PSN: PSP downloads its digital-only set in one click, under its short name", async () => {
  const calls = renderPage();
  const psp = await screen.findByTestId("dats-psp");
  const button = within(psp).getByRole("button", { name: "PSN" });
  expect(button).toHaveAttribute(
    "title",
    "No-Intro PSN (libretro-database mirror) (identification only)",
  );
  await userEvent.click(button);
  expect(calls.some((c) => c.url.endsWith("/dats/psp/download?source=psn"))).toBe(true);
});

test("only platforms with a set are listed until All platforms is ticked", async () => {
  renderPage();
  const toggle = await screen.findByRole("checkbox", { name: /All platforms/ });
  expect(toggle).not.toBeChecked();
  expect(screen.getByTestId("dats-psx")).toBeInTheDocument();
  expect(screen.queryByTestId("dats-snes")).toBeNull();
  await userEvent.click(toggle);
  expect(screen.getByTestId("dats-snes")).toBeInTheDocument();
});

test("Wii U: its row offers the WUA list as a CSV download, no other row does", async () => {
  renderPage();
  const wiiu = await screen.findByTestId("dats-wiiu");
  const link = within(wiiu).getByRole("link", { name: "Download WUA list" });
  expect(link).toHaveAttribute("href", "/api/wiiu/list.csv");
  expect(screen.getAllByRole("link", { name: "Download WUA list" })).toHaveLength(1);
});
