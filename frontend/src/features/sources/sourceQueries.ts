import { useQuery } from "@tanstack/react-query";
import {
  fetchEnvironmentLogSourcesSummary,
  fetchEnvironmentSources,
} from "./environmentSourcesResource";
import { environmentQueryKeys } from "../environments/environmentQueries";
import { sourceSyncStatusPollInterval } from "./sourceWorkspaceModel";

type EnvironmentSourcesQueryOptions = {
  environmentId: number | null;
  enabled: boolean;
};

export function useEnvironmentSourcesQuery({
  environmentId,
  enabled,
}: EnvironmentSourcesQueryOptions) {
  return useSourcesQuery({ environmentId, enabled }, "full");
}

export function useDiagnosticsLogSourcesQuery({
  environmentId,
  enabled,
}: EnvironmentSourcesQueryOptions) {
  return useSourcesQuery({ environmentId, enabled }, "logs-summary");
}

function useSourcesQuery(
  { environmentId, enabled }: EnvironmentSourcesQueryOptions,
  view: "full" | "logs-summary",
) {
  const logsOnly = view === "logs-summary";
  const sourceKey = environmentId ? environmentQueryKeys.sources(environmentId) : null;
  return useQuery({
    queryKey: sourceKey
      ? (logsOnly ? [...sourceKey, view] : sourceKey)
      : ["environments", logsOnly ? "no-log-sources-summary" : "no-sources"],
    queryFn: ({ signal }) => logsOnly
      ? fetchEnvironmentLogSourcesSummary(environmentId!, signal)
      : fetchEnvironmentSources(environmentId!, signal),
    enabled: environmentId !== null && enabled,
    staleTime: 0,
    refetchInterval: (current) =>
      sourceSyncStatusPollInterval(current.state.data?.statuses ?? {}),
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: "always",
  });
}
