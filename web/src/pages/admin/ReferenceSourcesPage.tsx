import {
  Alert,
  Anchor,
  Autocomplete,
  Button,
  Checkbox,
  Drawer,
  Group,
  Progress,
  PasswordInput,
  Radio,
  Select,
  Stack,
  Switch,
  Table,
  Text,
  TextInput,
  Title,
  VisuallyHidden,
} from "@mantine/core";
import { useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useEffect, useRef, useState } from "react";

import { ApiError } from "@/api/fetcher";
import type {
  CheckEvent,
  LayerRead,
  SourceRead,
  SourcesCheckEvent,
  StateRead,
} from "@/api/generated";
import {
  getReferenceListSourceChecksQueryKey,
  getReferenceListSourcesQueryKey,
  useReferenceCreateSource,
  useReferenceListLayers,
  useReferenceListSourceChecks,
  useReferenceListSources,
  useReferenceListStates,
  useReferenceUpdateSource,
} from "@/api/generated";
import { checkSource, runSourceChecks } from "@/api/streams";
import { DateSettingsMenu } from "@/dates/DateSettingsMenu";
import { useDateSettings } from "@/dates/dateSettings";
import { formatDate } from "@/dates/formatDate";

import { percentDone, stageText } from "./progressText";
import classes from "./ReferenceSourcesPage.module.css";

/** The State option for a source that covers every state. */
const FEDERAL = "FEDERAL";

/** The formats a web service can be read as. */
const SERVICE_FORMATS = [
  { value: "ESRIJSON", label: "ArcGIS service" },
  { value: "WFS", label: "WFS" },
];

/** A share's file name or layer name must hold `{county}`. */
const COUNTY = "{county}";

/**
 * The form's values. `serviceFormat` is how a service link is read. `format` is what
 * Check link found, and stays empty until the link is checked. `fileName` and
 * `shareLayer` are a share's county files and the layer in each, both with `{county}`.
 */
interface FormValues {
  layer: string;
  state: string | null;
  checkState: string | null;
  downloadUrl: string;
  accessType: string;
  serviceFormat: string;
  format: string | null;
  sourceLayer: string | null;
  fileName: string;
  shareLayer: string;
  datasetLayers: { name: string; fields: string[] }[];
  keep: Record<string, string[]> | null;
  clipToState: boolean;
  license: string;
  attribution: string;
  isEnabled: boolean;
  isHeavy: boolean;
}

const EMPTY_FORM: FormValues = {
  layer: "",
  state: null,
  checkState: null,
  downloadUrl: "",
  accessType: "file",
  serviceFormat: "ESRIJSON",
  format: null,
  sourceLayer: null,
  fileName: "",
  shareLayer: "",
  datasetLayers: [],
  keep: null,
  clipToState: false,
  license: "",
  attribution: "",
  isEnabled: true,
  isHeavy: false,
};

/** Whether a name can be a layer: lowercase `schema.table`, such as `energy.pipelines`. */
const LAYER_NAME = /^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$/;

/**
 * The form's values for an existing source. Its fields show again once the link is
 * checked.
 */
function formFromSource(source: SourceRead): FormValues {
  const share = source.access_type === "share";
  return {
    ...EMPTY_FORM,
    layer: source.layer,
    state: source.state ?? FEDERAL,
    downloadUrl: source.download_url,
    accessType: source.access_type,
    serviceFormat: source.access_type === "service" ? source.format : "ESRIJSON",
    format: source.format,
    sourceLayer: share ? null : source.source_layer,
    fileName: source.file_name ?? "",
    shareLayer: share ? (source.source_layer ?? "") : "",
    datasetLayers: share ? [] : [{ name: source.source_layer ?? "", fields: [] }],
    keep: source.keep,
    clipToState: source.clip_to_state,
    license: source.license ?? "",
    attribution: source.attribution ?? "",
    isEnabled: source.is_enabled,
    isHeavy: source.is_heavy,
  };
}

/**
 * Whether a dataset layer is a share's layer for one county, such as `pipe001l` for
 * `pipe{county}l`.
 */
function isShareLayer(name: string, shareLayer: string): boolean {
  const [before = "", after = ""] = shareLayer.split(COUNTY);
  const escape = (text: string) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return new RegExp(`^${escape(before)}[0-9A-Za-z]+${escape(after)}$`).test(name);
}

/**
 * Turn a failed request into the message to show. FastAPI puts it in `detail`.
 */
function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    const body: unknown = error.body;
    if (typeof body === "object" && body !== null && "detail" in body) {
      const { detail } = body;
      if (typeof detail === "string") return detail;
      if (Array.isArray(detail)) return detail.map(String).join("; ");
    }
  }
  return error instanceof Error ? error.message : String(error);
}

/**
 * What a running link check is doing: opening the link, downloading, unzipping, or
 * reading fields.
 */
function checkText(event: CheckEvent | null): string {
  return stageText(event?.stage, event?.progress_done, event?.progress_total) ?? "Opening the link";
}

/**
 * What a running Check for updates is doing, such as `Checking Wetlands for TX (3 of 12)`.
 */
function updatesText(event: SourcesCheckEvent | null, layerTitle: (name: string) => string) {
  if (event === null || event.layer === undefined || event.layer === null) {
    return "Starting the check";
  }
  const position = (event.checked ?? 0) + 1;
  return `Checking ${layerTitle(event.layer)} for ${event.state} (${position} of ${event.total})`;
}

/**
 * A source's name for people: its layer title and state, such as `Wetlands, Federal`.
 */
function sourceName(source: SourceRead, layers: LayerRead[]): string {
  const title = layers.find((layer) => layer.name === source.layer)?.title ?? source.layer;
  return `${title}, ${source.state ?? "Federal"}`;
}

/**
 * The Layer box's suggestions: each layer's name, grouped under its group.
 */
function layerOptions(layers: LayerRead[]) {
  const groups = new Map<string, string[]>();
  for (const layer of layers) {
    groups.set(layer.group, [...(groups.get(layer.group) ?? []), layer.name]);
  }
  return [...groups].map(([group, items]) => ({ group, items }));
}

interface SourceFormProps {
  editing: SourceRead | null;
  layers: LayerRead[];
  states: StateRead[];
  onSaved: () => void;
}

/**
 * The Add source and Edit source form.
 *
 * The layer is picked from the existing layers, or typed as a new `schema.table` name.
 * Check link opens the link and fills in the format and the dataset's layers and fields.
 * A load keeps every field. While the check runs, a bar shows the download's progress,
 * then the unzip's, then reading the fields. The load uses the file Check link
 * downloaded. Save stays off until the link is checked, and again after the layer,
 * state, link, or type changes.
 *
 * A share is a page listing one file per county, such as the RRC's downloads. It needs
 * the file name and the layer name in each file, both with `{county}`. Check link opens
 * the first matching file.
 */
function SourceForm({ editing, layers, states, onSaved }: SourceFormProps) {
  const [form, setForm] = useState<FormValues>(editing ? formFromSource(editing) : EMPTY_FORM);

  // The running check's latest progress, whether a check is running, and why the last
  // one failed. Changing the link stops a running check.
  const [checkProgress, setCheckProgress] = useState<CheckEvent | null>(null);
  const [checking, setChecking] = useState(false);
  const [checkError, setCheckError] = useState<string | null>(null);
  const checkAbort = useRef<AbortController | null>(null);
  useEffect(() => () => checkAbort.current?.abort(), []);

  const [maintainerToken, setMaintainerToken] = useState("");
  const changesHeavy = form.isHeavy !== (editing?.is_heavy ?? false);
  const request = changesHeavy
    ? { headers: { "X-Reference-Maintainer-Token": maintainerToken } }
    : undefined;
  const create = useReferenceCreateSource({ mutation: { onSuccess: onSaved }, request });
  const update = useReferenceUpdateSource({ mutation: { onSuccess: onSaved }, request });
  const save = editing ? update : create;

  const federal = form.state === FEDERAL;
  const stateToCheck = federal ? form.checkState : form.state;

  /**
   * Change fields that decide what the link holds. The last check no longer applies.
   */
  function changeLink(values: Partial<FormValues>) {
    checkAbort.current?.abort();
    setChecking(false);
    setCheckError(null);
    setForm({
      ...form,
      ...values,
      format: null,
      sourceLayer: null,
      datasetLayers: [],
    });
  }

  async function runCheck() {
    if (!LAYER_NAME.test(form.layer) || stateToCheck === null) return;
    const abort = new AbortController();
    checkAbort.current = abort;
    setChecking(true);
    setCheckProgress(null);
    setCheckError(null);
    let finished = false;
    try {
      await checkSource(
        {
          layer: form.layer,
          state: stateToCheck,
          download_url: form.downloadUrl,
          access_type: form.accessType,
          format: form.accessType === "service" ? form.serviceFormat : "",
          file_name: form.accessType === "share" ? form.fileName : null,
        },
        (event) => {
          if (event.stage === "done" && event.result) {
            finished = true;
            const result = event.result;
            setForm((current) => ({
              ...current,
              format: current.accessType === "service" ? current.serviceFormat : result.format,
              sourceLayer:
                result.layers.length === 1
                  ? null
                  : (result.layers.find((item) => item.name === current.sourceLayer)?.name ??
                    result.layers[0]?.name ??
                    null),
              datasetLayers: result.layers,
            }));
          } else if (event.stage === "failed") {
            finished = true;
            setCheckError(event.error ?? "The link couldn't be checked.");
          } else {
            setCheckProgress(event);
          }
        },
        abort.signal,
      );
      if (!finished) {
        setCheckError("The check stopped before it finished.");
      }
    } catch (error) {
      if (abort.signal.aborted) return;
      setCheckError(errorMessage(error));
    }
    setChecking(false);
  }

  const share = form.accessType === "share";
  const shareReady = !share || (form.fileName.includes(COUNTY) && form.shareLayer.includes(COUNTY));

  function submit() {
    if (form.format === null || !shareReady) return;
    const settings = {
      download_url: form.downloadUrl,
      access_type: form.accessType,
      format: form.format,
      source_layer: share ? form.shareLayer : form.sourceLayer,
      file_name: share ? form.fileName : null,
      keep: form.keep,
      clip_to_state: form.clipToState,
      license: form.license || null,
      attribution: form.attribution || null,
      is_enabled: form.isEnabled,
    };
    if (editing) {
      update.mutate({
        sourceId: editing.id,
        data: {
          ...settings,
          ...(changesHeavy ? { is_heavy: form.isHeavy } : {}),
        },
      });
    } else {
      create.mutate({
        data: {
          layer: form.layer,
          state: federal ? null : form.state,
          ...settings,
          is_heavy: form.isHeavy,
        },
      });
    }
  }

  const fields = share
    ? (form.datasetLayers.find((item) => isShareLayer(item.name, form.shareLayer))?.fields ?? [])
    : (form.datasetLayers.find((item) => item.name === (form.sourceLayer ?? ""))?.fields ??
      form.datasetLayers[0]?.fields ??
      []);
  const stateOptions = states.map((state) => ({
    value: state.code,
    label: `${state.name} (${state.code})`,
  }));

  return (
    <Stack>
      {editing ? (
        <Text fw={700}>{sourceName(editing, layers)}</Text>
      ) : (
        <>
          <Autocomplete
            label="Layer"
            description="Pick a layer, or type a new one as schema.table, such as energy.pipelines"
            placeholder="schema.table"
            data={layerOptions(layers)}
            value={form.layer}
            onChange={(layer) => changeLink({ layer })}
            error={
              form.layer !== "" && !LAYER_NAME.test(form.layer)
                ? "Use lowercase schema.table, such as energy.pipelines"
                : null
            }
          />
          <Select
            label="State"
            placeholder="Federal or a state"
            data={[{ value: FEDERAL, label: "Federal" }, ...stateOptions]}
            value={form.state}
            onChange={(state) => changeLink({ state })}
            searchable
          />
        </>
      )}

      {federal && (
        <Select
          label="Check with"
          description="The state to fill in the link with when checking it"
          placeholder="Pick a state"
          data={stateOptions}
          value={form.checkState}
          onChange={(checkState) => setForm({ ...form, checkState })}
          searchable
        />
      )}

      <TextInput
        label="Link"
        description="Can hold {state} and {fips}"
        value={form.downloadUrl}
        onChange={(event) => changeLink({ downloadUrl: event.currentTarget.value })}
      />

      <Radio.Group
        label="Type"
        value={form.accessType}
        onChange={(accessType) => changeLink({ accessType })}
      >
        <Group>
          <Radio value="file" label="File" />
          <Radio value="service" label="Service" />
          <Radio value="share" label="Share" />
        </Group>
      </Radio.Group>

      {share && (
        <>
          <TextInput
            label="File name"
            description="Each county's file in the share, with {county}, such as pipeline{county}.zip"
            value={form.fileName}
            onChange={(event) => changeLink({ fileName: event.currentTarget.value })}
            error={
              form.fileName !== "" && !form.fileName.includes(COUNTY)
                ? "Put {county} where the county code goes"
                : null
            }
          />
          <TextInput
            label="Layer name"
            description="The shapefile in each file, with {county}, such as pipe{county}l"
            value={form.shareLayer}
            onChange={(event) => setForm({ ...form, shareLayer: event.currentTarget.value })}
            error={
              form.shareLayer !== "" && !form.shareLayer.includes(COUNTY)
                ? "Put {county} where the county code goes"
                : null
            }
          />
        </>
      )}

      {form.accessType === "service" && (
        <Select
          label="Service type"
          data={SERVICE_FORMATS}
          value={form.serviceFormat}
          onChange={(serviceFormat) => changeLink({ serviceFormat: serviceFormat ?? "ESRIJSON" })}
          allowDeselect={false}
        />
      )}

      <Group>
        <Button
          variant="default"
          onClick={() => void runCheck()}
          disabled={
            checking ||
            !LAYER_NAME.test(form.layer) ||
            stateToCheck === null ||
            form.downloadUrl === "" ||
            (share && !form.fileName.includes(COUNTY))
          }
        >
          Check link
        </Button>
      </Group>

      {checking && (
        <Stack gap={4}>
          <Progress
            value={percentDone(checkProgress?.progress_done, checkProgress?.progress_total) ?? 100}
            striped
            animated
            aria-label="Check link progress"
          />
          <Text size="sm">{checkText(checkProgress)}</Text>
        </Stack>
      )}

      {checkError !== null && (
        <Alert color="var(--color-rust)" title="The link couldn't be checked">
          {checkError}
        </Alert>
      )}

      {form.format !== null && (
        <>
          <div>
            <Text size="sm" fw={700}>
              Format
            </Text>
            <Text>{form.format}</Text>
          </div>

          {!share && form.datasetLayers.length > 1 && (
            <Select
              label="Dataset layer"
              data={form.datasetLayers.map((item) => item.name).filter(Boolean)}
              value={form.sourceLayer}
              onChange={(sourceLayer) => setForm({ ...form, sourceLayer })}
            />
          )}

          {fields.length > 0 && (
            <div>
              <Text size="sm" fw={700}>
                Fields
              </Text>
              <Text size="sm" className={classes.fields} aria-label="Fields">
                {fields.join(", ")}
              </Text>
            </div>
          )}
        </>
      )}

      <Checkbox
        label="Clip to the state line"
        checked={form.clipToState}
        onChange={(event) => setForm({ ...form, clipToState: event.currentTarget.checked })}
      />
      <TextInput
        label="License"
        value={form.license}
        onChange={(event) => setForm({ ...form, license: event.currentTarget.value })}
      />
      <TextInput
        label="Attribution"
        value={form.attribution}
        onChange={(event) => setForm({ ...form, attribution: event.currentTarget.value })}
      />
      <Checkbox
        label="Enabled"
        description="Loads use only enabled sources"
        checked={form.isEnabled}
        onChange={(event) => setForm({ ...form, isEnabled: event.currentTarget.checked })}
      />

      <Switch
        label="Heavy"
        description="Applies when a load is requested."
        checked={form.isHeavy}
        onChange={(event) => setForm({ ...form, isHeavy: event.currentTarget.checked })}
      />
      {changesHeavy && (
        <PasswordInput
          label="Source maintainer token"
          value={maintainerToken}
          onChange={(event) => setMaintainerToken(event.currentTarget.value)}
          required
        />
      )}
      {editing && (
        <Anchor
          size="sm"
          href="https://github.com/MasTec-Geomatics/Project-Atlas/blob/main/docs/adr/0018-reference-data-loading.md#recovering-queued-loads-after-a-heavy-change"
          target="_blank"
          rel="noreferrer"
        >
          Recover queued loads after a Heavy change
        </Anchor>
      )}

      {save.isError && (
        <Alert color="var(--color-rust)" title="The source wasn't saved">
          {errorMessage(save.error)}
        </Alert>
      )}

      <Group justify="flex-end">
        <Button
          onClick={submit}
          disabled={form.format === null || !shareReady || (changesHeavy && !maintainerToken)}
          loading={save.isPending}
        >
          Save
        </Button>
      </Group>
    </Stack>
  );
}

/**
 * Group sources by their layer's group, such as `Water`, in the order the layers come.
 */
function groupSources(sources: SourceRead[], layers: LayerRead[]) {
  const groups = new Map<string, { source: SourceRead; layer: LayerRead | undefined }[]>();
  for (const layer of layers) {
    for (const source of sources.filter((item) => item.layer === layer.name)) {
      groups.set(layer.group, [...(groups.get(layer.group) ?? []), { source, layer }]);
    }
  }
  return [...groups];
}

/**
 * Admin page for the reference database's sources: where each layer downloads from,
 * for one state or for every state.
 *
 * Check for updates checks every loaded source for a newer file, showing each source as
 * it's checked, then lists what it found. Sources show in one table per group, with the
 * same column widths in every table. Add source and Edit open the source form in a panel
 * on the right.
 */
export function ReferenceSourcesPage() {
  const queryClient = useQueryClient();
  // The source being edited, `new` for Add source, or null when the form is closed.
  const [editing, setEditing] = useState<SourceRead | "new" | null>(null);

  const sources = useReferenceListSources();
  const layers = useReferenceListLayers();
  const states = useReferenceListStates();
  const checks = useReferenceListSourceChecks();

  // Check for updates: whether it's running, its newest line, and why it couldn't finish.
  // Leaving the page stops reading the answer; the check itself still finishes.
  const [checkingUpdates, setCheckingUpdates] = useState(false);
  const [updatesProgress, setUpdatesProgress] = useState<SourcesCheckEvent | null>(null);
  const [updatesError, setUpdatesError] = useState<string | null>(null);
  const updatesAbort = useRef<AbortController | null>(null);
  useEffect(() => () => updatesAbort.current?.abort(), []);

  const allSources = sources.data?.data ?? [];
  const allLayers = layers.data?.data ?? [];
  const allStates = states.data?.data ?? [];
  const lastCheck = checks.data?.data;
  const dateSettings = useDateSettings();
  const layerTitle = (name: string) =>
    allLayers.find((layer) => layer.name === name)?.title ?? name;

  async function checkForUpdates() {
    const abort = new AbortController();
    updatesAbort.current = abort;
    setCheckingUpdates(true);
    setUpdatesProgress(null);
    setUpdatesError(null);
    let finished = false;
    try {
      await runSourceChecks((event) => {
        if (event.stage === "checking") {
          setUpdatesProgress(event);
        } else {
          finished = true;
          if (event.stage === "failed") {
            setUpdatesError(event.error ?? "The check couldn't finish.");
          }
        }
      }, abort.signal);
      if (!finished) {
        setUpdatesError("The check stopped before it finished.");
      }
    } catch (error) {
      if (abort.signal.aborted) return;
      setUpdatesError(errorMessage(error));
    }
    setCheckingUpdates(false);
    await queryClient.invalidateQueries({ queryKey: getReferenceListSourceChecksQueryKey() });
  }

  async function saved() {
    setEditing(null);
    // A source's settings decide which check results still apply.
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: getReferenceListSourcesQueryKey() }),
      queryClient.invalidateQueries({ queryKey: getReferenceListSourceChecksQueryKey() }),
    ]);
  }

  return (
    <>
      <header className={classes.header}>
        <Title order={1}>Reference database</Title>
      </header>

      <main className={classes.content}>
        <Group justify="space-between" align="start">
          <Title order={2} className={classes.accent}>
            Sources
          </Title>
          <Group>
            <Anchor component={Link} to="/admin/reference">
              Load layers
            </Anchor>
            <Button onClick={() => setEditing("new")}>Add source</Button>
            <DateSettingsMenu />
          </Group>
        </Group>

        <section className={classes.group}>
          <Group justify="space-between" align="center">
            <Title order={3}>Updates</Title>
            <Button
              variant="default"
              onClick={() => void checkForUpdates()}
              disabled={checkingUpdates}
            >
              Check for updates
            </Button>
          </Group>
          {checkingUpdates && (
            <Stack gap={4}>
              <Progress
                value={percentDone(updatesProgress?.checked, updatesProgress?.total) ?? 100}
                striped
                animated
                aria-label="Check for updates progress"
              />
              <Text size="sm">{updatesText(updatesProgress, layerTitle)}</Text>
            </Stack>
          )}
          {lastCheck && (
            <Text size="sm">
              {lastCheck.checked_at === null
                ? "Not checked for updates yet"
                : `Last checked ${formatDate(lastCheck.checked_at, dateSettings)}`}
            </Text>
          )}
          {updatesError !== null && (
            <Alert color="var(--color-rust)" title="The check didn't finish">
              {updatesError}
            </Alert>
          )}
          {lastCheck && lastCheck.checked_count > 0 && (
            <Text>
              {lastCheck.updates.length === 0 && "The latest source checks found no updates. "}
              {`Loads checked: ${lastCheck.checked_count}.`}
            </Text>
          )}
          {lastCheck && lastCheck.unchecked_count > 0 && (
            <Text size="sm">
              {`Loads not checked: ${lastCheck.unchecked_count}. They need a check, or have no file to check, such as a service or share.`}
            </Text>
          )}
          {lastCheck && lastCheck.updates.length > 0 && (
            <Table.ScrollContainer minWidth={0} type="native">
              <Table
                withTableBorder
                withColumnBorders
                className={classes.updates}
                aria-label="Updates"
              >
                <Table.Thead>
                  <Table.Tr className={classes.headRow}>
                    <Table.Th>Layer</Table.Th>
                    <Table.Th>State</Table.Th>
                    <Table.Th>Last loaded</Table.Th>
                    <Table.Th>Update</Table.Th>
                  </Table.Tr>
                </Table.Thead>
                <Table.Tbody>
                  {lastCheck.updates.map((update) => (
                    <Table.Tr key={`${update.layer}|${update.state}`}>
                      <Table.Th scope="row">{layerTitle(update.layer)}</Table.Th>
                      <Table.Td>{update.state}</Table.Td>
                      <Table.Td>
                        {update.last_pulled === null
                          ? "Never"
                          : formatDate(update.last_pulled, dateSettings)}
                      </Table.Td>
                      <Table.Td>
                        {update.error === null
                          ? "Newer file available"
                          : `Couldn't check: ${update.error}`}
                        {update.federal_only && (
                          <Text size="sm">
                            {`Loaded from federal sources only. Loading ${update.state} on its own uses its state source instead, if it has one.`}
                          </Text>
                        )}
                      </Table.Td>
                    </Table.Tr>
                  ))}
                </Table.Tbody>
              </Table>
            </Table.ScrollContainer>
          )}
        </section>

        {sources.isSuccess && allSources.length === 0 && <Text>No sources yet.</Text>}

        {groupSources(allSources, allLayers).map(([group, rows]) => (
          <section key={group} className={classes.group}>
            <Title order={3}>{group}</Title>
            <Table.ScrollContainer minWidth={0} type="native">
              <Table withTableBorder withColumnBorders className={classes.table} aria-label={group}>
                <colgroup>
                  <col className={classes.layerColumn} />
                  <col className={classes.stateColumn} />
                  <col className={classes.linkColumn} />
                  <col className={classes.formatColumn} />
                  <col className={classes.enabledColumn} />
                  <col className={classes.enabledColumn} />
                  <col className={classes.editColumn} />
                </colgroup>
                <Table.Thead>
                  <Table.Tr className={classes.headRow}>
                    <Table.Th>Layer</Table.Th>
                    <Table.Th>State</Table.Th>
                    <Table.Th>Link</Table.Th>
                    <Table.Th>Format</Table.Th>
                    <Table.Th>Enabled</Table.Th>
                    <Table.Th>Heavy</Table.Th>
                    <Table.Th>
                      <VisuallyHidden>Edit</VisuallyHidden>
                    </Table.Th>
                  </Table.Tr>
                </Table.Thead>
                <Table.Tbody>
                  {rows.map(({ source, layer }) => (
                    <Table.Tr key={source.id}>
                      <Table.Th scope="row">{layer?.title ?? source.layer}</Table.Th>
                      <Table.Td>{source.state ?? "Federal"}</Table.Td>
                      <Table.Td className={classes.link} title={source.download_url}>
                        {source.download_url}
                      </Table.Td>
                      <Table.Td>{source.format}</Table.Td>
                      <Table.Td>{source.is_enabled ? "Yes" : "No"}</Table.Td>
                      <Table.Td>{source.is_heavy ? "Yes" : "No"}</Table.Td>
                      <Table.Td>
                        <Button
                          variant="default"
                          size="xs"
                          aria-label={`Edit ${sourceName(source, allLayers)}`}
                          onClick={() => setEditing(source)}
                        >
                          Edit
                        </Button>
                      </Table.Td>
                    </Table.Tr>
                  ))}
                </Table.Tbody>
              </Table>
            </Table.ScrollContainer>
          </section>
        ))}
      </main>

      <Drawer
        opened={editing !== null}
        onClose={() => setEditing(null)}
        position="right"
        size="lg"
        title={editing === "new" ? "Add source" : "Edit source"}
      >
        {editing !== null && (
          <SourceForm
            key={editing === "new" ? "new" : editing.id}
            editing={editing === "new" ? null : editing}
            layers={allLayers}
            states={allStates}
            onSaved={() => void saved()}
          />
        )}
      </Drawer>
    </>
  );
}
