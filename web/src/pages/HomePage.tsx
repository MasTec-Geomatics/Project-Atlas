import { Anchor, Group, Stack, Text, Title } from "@mantine/core";
import { Link } from "@tanstack/react-router";

// Release builds get the version from the tag; dev and tests have none.
const version = import.meta.env.VITE_APP_VERSION;
const versionLabel = version ? `v${version}` : "dev";

/**
 * Homepage: the project title with its version, and a link to the Reference Loaders page.
 */
export function HomePage() {
  return (
    <Stack p="xl" gap="sm">
      <Group gap="xs" align="baseline">
        <Title>Project Atlas</Title>
        <Text size="sm" c="dimmed">
          {versionLabel}
        </Text>
      </Group>

      <Anchor component={Link} to="/admin/reference">
        Reference Loaders
      </Anchor>
    </Stack>
  );
}
