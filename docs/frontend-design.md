# Frontend Design System
## Soft Blue Cloud – Hybrid Workspace

**Status:** Design specification  
**Scope:** Complete private cloud frontend  
**Themes:** Light, Dark and System  
**Design direction:** Soft, Blue, Hybrid, Balanced

---

# 1. Project vision

Design and implement a complete, cohesive frontend design system for a modern private cloud platform.

The application should feel like a premium productivity workspace, combining:

- The simplicity of a modern cloud file manager.
- The visual quality of a premium SaaS application.
- The flexibility of a desktop workspace.
- The usability of a modern operating system.

The interface should be calm, professional, intuitive and visually consistent.

The design must support both Light and Dark themes as first-class experiences.

Do not design individual pages independently. All modules must share the same visual language, layout principles, components and design tokens.

# 2. Design identity

## Visual direction

Use a Soft Blue design language.

Characteristics:
- Soft neutral backgrounds.
- White and dark elevated surfaces.
- Blue as the primary accent color.
- Subtle shadows and borders.
- Rounded but restrained corners.
- Clean typography.
- Balanced information density.
- Consistent outline iconography.
- Minimal and functional animations.

Avoid:
- Excessive gradients.
- Excessive glassmorphism.
- Strong shadows.
- Oversaturated colors.
- Unnecessary decorative elements.
- Excessive card nesting.
- Unnecessary borders around every element.

The interface should prioritize content and functionality.

# 3. Design tokens

All colors must be defined through semantic CSS variables.

Never hardcode theme-specific colors inside individual components.

## Light theme

```css
:root,
[data-theme="light"] {
  color-scheme: light;

  --background: #F4F7FB;
  --surface: #FFFFFF;
  --surface-secondary: #F8FAFD;
  --surface-elevated: #FFFFFF;

  --primary: #296BCD;
  --primary-hover: #235FBA;
  --primary-active: #1E52A3;
  --primary-foreground: #FFFFFF;
  --primary-subtle: #E8F1FF;

  --secondary: #72A4E8;

  --foreground: #202C3D;
  --foreground-secondary: #53647A;
  --muted: #647285;

  --border: #E5EBF3;
  --border-strong: #D3DCE9;

  --success: #238560;
  --warning: #9D6C1E;
  --danger: #D04550;
  --info: #296BCD;

  --focus-ring: #5390E3;
}
```

## Dark theme

```css
[data-theme="dark"] {
  color-scheme: dark;

  --background: #151B26;
  --surface: #1D2634;
  --surface-secondary: #202C3B;
  --surface-elevated: #263345;

  --primary: #70A5F0;
  --primary-hover: #86B4F5;
  --primary-active: #5D94E2;
  --primary-foreground: #142239;
  --primary-subtle: #263B57;

  --secondary: #91B8EF;

  --foreground: #EDF3FB;
  --foreground-secondary: #C0CCDB;
  --muted: #9BAABE;

  --border: #303C4D;
  --border-strong: #43536A;

  --success: #5BC49A;
  --warning: #E9B35E;
  --danger: #F08088;
  --info: #70A5F0;

  --focus-ring: #91B8EF;
}
```

These are initial design values. Validate all combinations for WCAG 2.2 AA contrast requirements and adjust where necessary.

**Validated (2026-12-21).** The light values above were darkened where they
failed AA: primary (and hover, active, info), muted, success, warning, danger
and focus-ring. Two tokens were added: `--input-border` (light `#7B96BD`,
dark `#5B708F`) for the borders of controls, which need 3:1 where
`--border` only separates; and `--danger-foreground` (light `#FFFFFF`, dark
`#142239`) for text on danger. The implementation is
`src/cloud/core/static/tokens.css`; `tests/core/test_ui.py` checks every pair
in both themes.

## Additional design tokens

Define reusable tokens for:

- Spacing.
- Typography.
- Border radii.
- Shadows.
- Transitions.
- Z-index layers.
- Container widths.
- Sidebar dimensions.
- Header dimensions.

Suggested spacing scale:

| Token | Value |
|---|---:|
| xs | 4px |
| sm | 8px |
| md | 12px |
| lg | 16px |
| xl | 24px |
| 2xl | 32px |
| 3xl | 48px |

Suggested radii:

| Component | Radius |
|---|---:|
| Small controls | 6px |
| Buttons and inputs | 8px |
| Cards | 12px |
| Large panels | 16px |
| Modals | 16px |
| Pills | 999px |

# 4. Typography

Preferred typefaces:
- Inter
- Geist

Use a consistent typographic hierarchy.

| Element | Size |
|---|---:|
| Page title | 28px |
| Section title | 20px |
| Card title | 16px |
| Body | 14px |
| Secondary | 13px |
| Caption | 12px |

Use 400, 500, 600 and 700 font weights where appropriate.

Avoid unnecessarily large typography.

# 5. Application shell

Build one shared application shell.

## Desktop layout

The application consists of:

1. Primary sidebar.
2. Global topbar.
3. Main workspace.
4. Optional contextual right panel.

Suggested dimensions:

- Expanded sidebar: 250px.
- Collapsed sidebar: 72px.
- Topbar: 64px.
- Context panel: 320px.
- Main content: flexible.

## Sidebar

The sidebar must contain:

- Application logo and name.
- Primary navigation.
- Navigation groups.
- Optional storage indicator.
- User account access.
- Settings access.

Support expanded and collapsed modes.

Selected navigation items must use a subtle blue background and a clear visual indicator.

Do not make every navigation item a separate card.

## Topbar

The topbar must support:

- Global search.
- Breadcrumbs or current location.
- Notifications.
- Help access.
- User profile.
- Quick actions where relevant.

Keep the topbar consistent between modules.

## Contextual panel

The right panel should be optional.

Use it for:
- File properties.
- Sharing information.
- Activity.
- Preview information.
- AI context.
- Module-specific details.

It must be possible to open and close the panel without losing the current workspace state.

# 6. Navigation and modules

Implement the design system across the complete application.

## Dashboard

Provide:
- Welcome section.
- Storage usage.
- Recent files.
- Favorites.
- Shared items.
- Recent activity.
- Quick actions.

Avoid unnecessary analytics.

## File manager

This is a core module.

Provide:
- Grid view.
- List view.
- Breadcrumb navigation.
- File type icons.
- File thumbnails.
- Search.
- Sorting.
- Filtering.
- Multi-selection.
- Context menus.
- Drag and drop.
- Upload progress.
- Download actions.
- Sharing.
- File properties.
- File preview.
- Empty and loading states.

Grid and list layouts must use the same visual language.

File selection must be visually obvious in both themes.

## Documents

Provide:
- Document overview.
- File type indicators.
- Recent documents.
- Document previews.
- Integration with the existing document editor.

Keep third-party editor interfaces functionally intact. Apply the application theme around the editor wherever supported.

## Photos

Provide:
- Responsive gallery.
- Date grouping.
- Album navigation.
- Image previews.
- Fullscreen viewer.
- Image metadata.

## Sharing

Provide:
- Shared with me.
- Shared by me.
- Public links.
- Permissions.
- Expiration dates.
- Access management.

Make sharing permissions easy to understand.

## Chat

Provide:
- Conversation list.
- Active conversation.
- Message history.
- Message composer.
- Attachments.
- Search.
- Unread indicators.

## AI Assistant

Provide:
- Conversation history.
- Chat interface.
- File search context.
- Source references.
- Relevant file previews.
- Loading and streaming states.

AI-generated information must be visually distinguishable from source references and original documents.

## Calendar

Provide:
- Month, week and day views.
- Event details.
- Event creation.
- Navigation.
- Clear current-day indicator.

## Settings

Organize settings into categories:

- General.
- Appearance.
- Account.
- Security.
- Storage.
- Sharing.
- Devices.
- Integrations.
- Notifications.

Appearance settings must support Light, Dark and System themes.

# 7. Shared component library

Create reusable components.

## Core UI

- Button
- IconButton
- Input
- Textarea
- Select
- Checkbox
- Radio
- Switch
- Badge
- Tooltip
- Dropdown
- Tabs
- Dialog
- Drawer
- Popover
- Toast
- Progress
- Skeleton
- Avatar
- Breadcrumbs

## Layout

- AppShell
- Sidebar
- Topbar
- MainContent
- PageHeader
- Workspace
- ContextPanel
- SectionHeader

## File components

- FileCard
- FileList
- FileGrid
- FileIcon
- FilePreview
- FileContextMenu
- FileProperties
- UploadIndicator

Components must be composable and reusable.

Avoid duplicating UI logic between modules.

# 8. Theme implementation

Support three modes:

- Light
- Dark
- System

Requirements:

1. Use semantic CSS variables.
2. Persist the user's selected preference.
3. Follow the operating system when System is selected.
4. Avoid a flash of the incorrect theme during initial rendering.
5. Ensure every component supports both themes.
6. Ensure dialogs, dropdowns, tooltips and overlays use the correct theme.
7. Do not rely on CSS filters to convert Light components into Dark components.

The theme system should be centralized.

# 9. Responsive design

Desktop:
- Expanded sidebar by default.
- Multi-column layouts.
- Optional contextual panel.

Tablet:
- Collapsible sidebar.
- Reduced column counts.
- Contextual panel can overlay content.

Mobile:
- Compact navigation.
- Drawer-based navigation.
- Single-column content.
- Touch-friendly controls.
- Bottom sheets for contextual actions where appropriate.

Avoid horizontal overflow.

# 10. Interaction design

Use subtle animations and transitions.

Suggested duration:
- Hover: 150ms.
- Buttons: 150ms.
- Dropdowns: 180ms.
- Dialogs: 200ms.
- Sidebar: 200ms.

Use appropriate easing.

Respect prefers-reduced-motion.

Every interactive element must have:
- Default state.
- Hover state.
- Focus state.
- Active state.
- Disabled state where applicable.

Provide keyboard navigation and visible focus indicators.

# 11. Accessibility

Target WCAG 2.2 AA.

Requirements:
- Sufficient color contrast.
- Semantic HTML.
- Keyboard navigation.
- Accessible dialog behavior.
- Visible focus states.
- Appropriate ARIA attributes.
- Accessible form labels.
- Screen-reader-friendly status messages.

Do not communicate status through color alone.

# 12. Implementation workflow

Before making changes:

1. Inspect the existing repository.
2. Identify the frontend framework.
3. Identify existing styling and component libraries.
4. Identify existing routing and application architecture.
5. Identify already implemented modules.
6. Identify existing functionality that must be preserved.

Then:

1. Implement the design tokens.
2. Implement the theme provider.
3. Implement the global application shell.
4. Implement shared UI components.
5. Implement module-specific components.
6. Apply the design system to every module.
7. Test responsive behavior.
8. Test both themes.
9. Verify accessibility.
10. Remove duplicated and obsolete styling where appropriate.

Do not rewrite backend functionality or business logic as part of a frontend design task.

Do not introduce unnecessary dependencies.

Reuse existing project conventions wherever possible.

# 13. Definition of done

The implementation is complete when:

- All implemented modules use the same design system.
- Light mode works correctly.
- Dark mode works correctly.
- System mode works correctly.
- Theme preference persists.
- Navigation is consistent.
- All shared components have consistent styling.
- Responsive layouts work.
- Loading, empty and error states are designed.
- Keyboard navigation works.
- Existing application functionality is preserved.
- No unnecessary placeholder functionality is introduced.

# Final design principle

The private cloud should feel like one cohesive product, not a collection of separate applications.

Consistency, usability and clarity are more important than visual effects.

When in doubt, choose the simpler and more consistent design.