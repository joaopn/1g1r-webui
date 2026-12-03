import { useMutation } from "@tanstack/react-query";
import { KeyRound } from "lucide-react";
import { useRef, useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ApiError, api, upload } from "@/lib/api";
import { formatCount } from "@/lib/format";
import { invalidateFolder, keys, queryClient, useConsoleKeys } from "@/lib/queries";
import type { KeyStatus, KeysFolder } from "@/lib/types";

const errorText = (err: unknown) => (err instanceof ApiError ? err.message : String(err));

type Kind = "boot9" | "seeddb" | "prod_keys" | "wiiu_common_key" | "wiiu_keys";

/** One key file: whether it is there, and add / replace / remove buttons. `compact` puts the
 * title, the state and the help on one small line. */
export function KeyRow({
  kind,
  title,
  help,
  present,
  detail,
  label,
  accept = ".bin",
  paste,
  compact = false,
}: {
  kind: Kind;
  title: string;
  help: string;
  present: boolean;
  detail: string;
  label: string;
  /** The file picker's types. */
  accept?: string;
  /** The placeholder of a field the key can be pasted in, for keys that are short text. */
  paste?: string;
  compact?: boolean;
}) {
  const fileInput = useRef<HTMLInputElement>(null);
  const [pasted, setPasted] = useState("");
  const done = (status: KeyStatus) => {
    queryClient.setQueryData(keys.consoleKeys, status);
    // What can be decrypted changes with the keys.
    invalidateFolder(label);
  };
  const add = useMutation({
    mutationFn: (file: File) => api<KeyStatus>(`/keys/${kind}`, upload(file)),
    onSuccess: (status) => {
      toast.success(`${title} added`);
      done(status);
    },
    onError: (err) => toast.error(errorText(err)),
  });
  const remove = useMutation({
    mutationFn: () => api<KeyStatus>(`/keys/${kind}`, { method: "DELETE" }),
    onSuccess: (status) => {
      toast.success(`${title} removed`);
      done(status);
    },
    onError: (err) => toast.error(errorText(err)),
  });
  return (
    <li
      className={`flex flex-wrap items-center justify-between gap-3 ${compact ? "py-1" : "py-2"}`}
    >
      {compact ? (
        <p className="min-w-0 text-sm">
          {title}{" "}
          <span className={present ? "text-status-good" : "text-muted-foreground"}>· {detail}</span>{" "}
          <span className="text-muted-foreground">· {help}</span>
        </p>
      ) : (
        <div className="min-w-0">
          <p className="font-medium">
            {title}{" "}
            <span className={present ? "text-status-good" : "text-muted-foreground"}>
              · {detail}
            </span>
          </p>
          <p className="text-muted-foreground text-sm">{help}</p>
        </div>
      )}
      <div className="flex shrink-0 gap-2">
        {paste ? (
          <form
            className="flex gap-2"
            onSubmit={(event) => {
              event.preventDefault();
              // Sent as the file upload's content: the server reads a key file as text too.
              const file = new File([pasted.trim()], `${kind}.txt`);
              add.mutate(file, { onSuccess: () => setPasted("") });
            }}
          >
            <Input
              type="password"
              autoComplete="off"
              className="h-8 w-72"
              placeholder={paste}
              aria-label={`${title} text`}
              value={pasted}
              onChange={(event) => setPasted(event.target.value)}
            />
            <Button
              type="submit"
              variant="outline"
              size="sm"
              disabled={add.isPending || pasted.trim() === ""}
            >
              Save
            </Button>
          </form>
        ) : null}
        <Button
          variant="outline"
          size="sm"
          disabled={add.isPending}
          onClick={() => fileInput.current?.click()}
        >
          {present ? "Replace" : "Add"}
        </Button>
        {present ? (
          <Button
            variant="outline"
            size="sm"
            disabled={remove.isPending}
            onClick={() => remove.mutate()}
          >
            Remove
          </Button>
        ) : null}
        <input
          ref={fileInput}
          type="file"
          accept={accept}
          className="hidden"
          aria-label={`${title} file`}
          onChange={(event) => {
            const file = event.target.files?.[0];
            if (file) add.mutate(file);
            event.target.value = "";
          }}
        />
      </div>
    </li>
  );
}

/** Each console key a Conversion page may offer: its row, from the stored status. */
const ROWS: Record<
  string,
  (status: KeyStatus) => {
    kind: Kind;
    title: string;
    help: string;
    present: boolean;
    detail: string;
    accept?: string;
    paste?: string;
  }
> = {
  boot9: (data) => ({
    kind: "boot9",
    title: "boot9",
    help: "boot9.bin or boot9_prot.bin: needed to decrypt anything.",
    present: data.boot9,
    detail: data.boot9 ? "added" : "missing",
  }),
  seeddb: (data) => ({
    kind: "seeddb",
    title: "seeddb",
    help: "seeddb.bin: only for titles encrypted with a seed (digital releases).",
    present: data.seeddb !== null,
    detail:
      data.seeddb === null
        ? "not added"
        : `${formatCount(data.seeddb)} ${data.seeddb === 1 ? "seed" : "seeds"}`,
  }),
  wiiu_common_key: (data) => ({
    kind: "wiiu_common_key",
    title: "Wii U common key",
    help: "The key as 16 bytes, or as 32 hex characters in a text file.",
    present: data.wiiu_common_key,
    detail: data.wiiu_common_key ? "added" : "missing",
    accept: ".bin,.key,.txt",
    paste: "Paste the key (32 hex characters)",
  }),
  wiiu_keys: (data) => ({
    kind: "wiiu_keys",
    title: "keys.txt",
    help: "Cemu's format, one disc key per line",
    present: data.wiiu_keys !== null,
    detail:
      data.wiiu_keys === null
        ? "not added"
        : `${formatCount(data.wiiu_keys)} ${data.wiiu_keys === 1 ? "key" : "keys"}`,
    accept: ".txt",
  }),
};

/** Keys of single games, shown under Game keys with the set's keys subfolder rather than in
 * the list of console keys. */
const GAME_KEYS: string[] = ["wiiu_keys"];

/** What the keys are for, by the first key the platform offers. */
const INTROS: Record<string, string> = {
  boot9:
    "Encrypted card images are decrypted with keys dumped from your own 3DS (GodMode9). They are kept in the app's data folder, shared by every 3DS folder, and never sent anywhere.",
  wiiu_common_key:
    "Wii U discs are decrypted with the common key and each disc's own key, from the set's keys folder or keys.txt. Keys added here stay in the app's data folder, shared by every Wii U folder, and are never sent anywhere.",
};

/** The console keys a platform's conversion needs (`kinds`, from the platform's meta), added
 * here and kept in the app's data folder. `keysFolder`: the subfolder where the set keeps
 * each disc's key, with the keys found in it offered as one keys.txt download. */
export function ConsoleKeys({
  label,
  kinds,
  keysFolder = null,
}: {
  label: string;
  kinds: string[];
  keysFolder?: KeysFolder | null;
}) {
  const status = useConsoleKeys();
  const data = status.data;
  const intro = kinds.length > 0 ? INTROS[kinds[0]] : undefined;
  const known = kinds.filter((kind) => kind in ROWS);
  const consoleKinds = known.filter((kind) => !GAME_KEYS.includes(kind));
  const gameKinds = known.filter((kind) => GAME_KEYS.includes(kind));
  return (
    <section className="rounded-lg border border-border bg-card px-4 py-3">
      <h2 className="flex items-center gap-2 font-semibold">
        <KeyRound className="size-4" aria-hidden="true" />
        Console keys
      </h2>
      {intro ? <p className="mt-1 text-muted-foreground text-sm">{intro}</p> : null}
      {data && consoleKinds.length > 0 ? (
        <ul className="mt-2 divide-y divide-border">
          {consoleKinds.map((kind) => (
            <KeyRow key={kind} {...ROWS[kind](data)} label={label} />
          ))}
        </ul>
      ) : null}
      {keysFolder || gameKinds.length > 0 ? (
        <div className="mt-2 border-border border-t pt-3" data-testid="game-keys">
          <h3 className="font-medium text-sm">Game keys</h3>
          <ul className="mt-1">
            {keysFolder ? (
              <li className="flex min-h-8 items-center py-1">
                <p className="text-sm" data-testid="keys-folder">
                  Keys subfolder <code className="text-xs">{keysFolder.name}/</code>{" "}
                  {keysFolder.present ? (
                    <>
                      <span className="text-muted-foreground">
                        · {formatCount(keysFolder.keys)}{" "}
                        {keysFolder.keys === 1 ? "disc key" : "disc keys"} found ·
                      </span>{" "}
                      <a
                        href={`/api/folders/${encodeURIComponent(label)}/wiiu-keys.txt`}
                        download="keys.txt"
                        className="underline underline-offset-2"
                      >
                        Download keys.txt
                      </a>
                    </>
                  ) : (
                    <span className="text-muted-foreground">
                      · not found in this set: create it and put each disc's zipped key there, named
                      like the disc
                    </span>
                  )}
                </p>
              </li>
            ) : null}
            {data
              ? gameKinds.map((kind) => (
                  <KeyRow key={kind} {...ROWS[kind](data)} label={label} compact />
                ))
              : null}
          </ul>
        </div>
      ) : null}
    </section>
  );
}
