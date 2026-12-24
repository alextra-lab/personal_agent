import { ProjectsView } from '@/components/ProjectsView';

export const metadata = { title: 'Projects — Seshat' };

export default function ProjectsPage() {
  return (
    <main className="h-full overflow-y-auto">
      <ProjectsView />
    </main>
  );
}
