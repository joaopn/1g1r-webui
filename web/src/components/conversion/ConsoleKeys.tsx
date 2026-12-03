import { useMutation } from "@tanstack/react-query";
import { KeyRound } from "lucide-react";
import { useRef } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { ApiError, api, upload } from "@/lib/api";
import { formatCount } from "@/lib/format";
import { invalidateFolder, keys, queryClient, useConsoleKeys } from "@/lib/queries";
import type { KeyStatus } from "@/lib/types";

const errorText = (err: unknown) => (err instanceof ApiError ? err.message : String(err));

type Kind = "boot9" | "seeddb" | "prod_keys" | "wiiu_common_key" | "wiiu_keys";

/** One key file: whether it is there, and add / replace / remove buttons. */
export function KeyRow({
  kind,
  title,
  help,
  present,
  detail,
  label,
  accept = ".bin",
}: {
  kind: Kind;
  title: string;
  help: string;
  present: boolean;
  detail: string;
  label: string;
  /** The file picker's types. */
  accept?: string;
}) {
  const fileInput = useRef<HTMLInputElement>(null);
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
    <li className="flex flex-wrap items-center justify-between gap-3 py-2">
      <div className="min-w-0">
        <p className="font-medium">
          {title}{" "}
          <span className={present ? "text-status-good" : "text-muted-foreground"}>· {detail}</span>
        </p>
        <p className="text-muted-foreground text-sm">{help}</p>
      </div>
      <div className="flex shrink-0 gap-2">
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
  }),
  wiiu_keys: (data) => ({
    kind: "wiiu_keys",
    title: "keys.txt",
    help: "Cemu's keys.txt: one disc key per line.",
    present: data.wiiu_keys !== null,
    detail:
      data.wiiu_keys === null
        ? "not added"
        : `${formatCount(data.wiiu_keys)} ${data.wiiu_keys === 1 ? "key" : "keys"}`,
    accept: ".txt",
  }),
};

/** What the keys are for, by the first key the platform offers. */
const INTROS: Record<string, string> = {
  boot9:
    "Encrypted card images are decrypted with keys dumped from your own 3DS (GodMode9). They are kept in the app's data folder, shared by every 3DS folder, and never sent anywhere.",
  wiiu_common_key:
    "Wii U discs are decrypted with the common key and each disc's own key, from the set's keys folder or keys.txt. Keys added here stay in the app's data folder, shared by every Wii U folder, and are never sent anywhere.",
};

/** The console keys a platform's conversion needs (`kinds`, from the platform's meta), added
 * here and kept in the app's data folder. `discKeys`: the set keeps each disc's key in a
 * subfolder, offered as one keys.txt download. */
export function ConsoleKeys({
  label,
  kinds,
  discKeys = false,
}: {
  label: string;
  kinds: string[];
  discKeys?: boolean;
}) {
  const status = useConsoleKeys();
  const data = status.data;
  const intro = kinds.length > 0 ? INTROS[kinds[0]] : undefined;
  return (
    <section className="rounded-lg border border-border bg-card px-4 py-3">
      <h2 className="flex items-center gap-2 font-semibold">
        <KeyRound className="size-4" aria-hidden="true" />
        Console keys
      </h2>
      {intro ? <p className="mt-1 text-muted-foreground text-sm">{intro}</p> : null}
      {discKeys ? (
        <p className="mt-1 text-sm">
          <a
            href={`/api/folders/${encodeURIComponent(label)}/wiiu-keys.txt`}
            download="keys.txt"
            className="underline underline-offset-2"
          >
            Download keys.txt
          </a>{" "}
          <span className="text-muted-foreground">
            · the disc keys in this folder's keys subfolder
          </span>
        </p>
      ) : null}
      {data ? (
        <ul className="mt-2 divide-y divide-border">
          {kinds
            .filter((kind) => kind in ROWS)
            .map((kind) => (
              <KeyRow key={kind} {...ROWS[kind](data)} label={label} />
            ))}
        </ul>
      ) : null}
    </section>
  );
}
