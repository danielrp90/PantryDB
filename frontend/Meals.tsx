import { useEffect, useRef, useState, type FormEvent } from 'react';
import { api, ApiError, errorMessage, type MealPlan, type MealSuggestion, type Recipe, type RecipeInput } from './api';
import { httpsRecipeUrl, RecipeUrlImport } from './RecipeImport';
import { RecipePhotoScanner } from './RecipePhotoScanner';
import { ShopMissing } from './ShopMissing';

type RefreshLists = () => Promise<void>;
type Added = { added: string[] };

function findRecipes(query: string) {
  return api<{ recipes: Recipe[]; warning: string | null }>('/recipes/search?q=' + encodeURIComponent(query));
}

function showAdded({ added }: Added) {
  return added.length ? `Added to grocery: ${added.join(', ')}.` : 'No new ingredients to add to grocery.';
}

function useAction() {
  const inFlight = useRef(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  async function run(action: () => Promise<void>, unavailable?: string) {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setError('');
    setNotice('');
    try { await action(); }
    catch (failure) {
      if (unavailable && failure instanceof ApiError && failure.status === 503) setNotice(unavailable);
      else setError(errorMessage(failure));
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }
  return { busy, notice, error, run, setNotice };
}

function Feedback({ error, notice }: { error: string; notice: string }) {
  return <>{error && <p className="notice error" role="alert">{error}</p>}{notice && <p className="notice" role="status">{notice}</p>}</>;
}

function Ingredients({ recipe }: { recipe: Recipe }) {
  const percent = Math.round(recipe.score * 100);
  return <>
    <div className="score"><progress value={recipe.score} max={1} aria-label="Pantry match" /><span>{percent}% on hand</span></div>
    {recipe.found_ingredients.length > 0 && <div className="ingredients"><strong>On hand</strong>
      <ul className="pills found">{recipe.found_ingredients.map((ingredient) => <li key={ingredient}>{ingredient}</li>)}</ul>
    </div>}
    {recipe.missing_ingredients.length > 0 && <div className="ingredients"><strong>Missing</strong>
      <ul className="pills missing">{recipe.missing_ingredients.map((ingredient) => <li key={ingredient}>{ingredient}</li>)}</ul>
    </div>}
    {!recipe.ingredients.length && <p className="muted">No ingredients listed.</p>}
  </>;
}

function RecipeDetails({ recipe }: { recipe: Recipe }) {
  return <>
    {recipe.servings && <p className="recipe-servings"><strong>Servings:</strong> {recipe.servings}</p>}
    {!!recipe.instructions?.length && <details className="recipe-instructions">
      <summary>Instructions</summary>
      <ol>{recipe.instructions.map((step, index) => <li key={index}>{step}</li>)}</ol>
    </details>}
  </>;
}

export function Recipes({ refreshLists, onSchedule, isActive, onOpenAiSettings }: {
  refreshLists: RefreshLists; onSchedule: (id: number) => void; isActive: boolean; onOpenAiSettings: () => void;
}) {
  const [saved, setSaved] = useState<Recipe[]>();
  const [loadError, setLoadError] = useState('');
  const [search, setSearch] = useState('');
  const [results, setResults] = useState<Recipe[]>();
  const submittedSearch = useRef<{ query: string } | undefined>(undefined);
  const [searchRefreshError, setSearchRefreshError] = useState('');
  const [searchWarning, setSearchWarning] = useState('');
  const [preferences, setPreferences] = useState('');
  const [suggestions, setSuggestions] = useState<MealSuggestion[]>([]);
  const [terms, setTerms] = useState<string[]>([]);
  const [suggesting, setSuggesting] = useState<'meals' | 'searches'>();
  const [shoppingRecipe, setShoppingRecipe] = useState<Recipe>();
  const action = useAction();
  useEffect(() => {
    if (!isActive) return;
    let active = true;
    api<Recipe[]>('/recipes').then((recipes) => {
      if (active) { setSaved(recipes); setLoadError(''); }
    })
      .catch((error) => { if (active) setLoadError(errorMessage(error)); });
    const submitted = submittedSearch.current;
    setSearchRefreshError('');
    setSearchWarning('');
    if (!submitted?.query) {
      submittedSearch.current = undefined;
      setResults(undefined);
    } else {
      findRecipes(submitted.query).then((found) => {
        if (active && submittedSearch.current === submitted) {
          setResults(found.recipes);
          setSearchWarning(found.warning ?? '');
        }
      }).catch((error) => {
        if (active && submittedSearch.current === submitted) {
          submittedSearch.current = undefined;
          setResults(undefined);
          setSearchRefreshError(errorMessage(error));
        }
      });
    }
    return () => { active = false; };
  }, [isActive]);

  function requestSuggestions(kind: 'meals' | 'searches') {
    const fallback = kind === 'meals' ? 'search or create a recipe' : 'search by typing a term';
    void action.run(async () => {
      setSuggesting(kind);
      const selectedPreferences = preferences.trim() || null;
      try {
        if (kind === 'meals') {
          setSuggestions([]);
          const meals = await api<MealSuggestion[]>('/suggestions/meals', 'POST', { preferences: selectedPreferences });
          setSuggestions(meals);
          if (!meals.length) action.setNotice(`No meal suggestions were returned. You can still ${fallback}.`);
        } else {
          setTerms([]);
          const searches = await api<string[]>('/suggestions/searches', 'POST', { source: 'recipes', preferences: selectedPreferences });
          setTerms([...new Set(searches)]);
          if (!searches.length) action.setNotice(`No search suggestions were returned. You can still ${fallback}.`);
        }
      } finally {
        setSuggesting(undefined);
      }
    }, `The local model is unavailable. You can still ${fallback}.`);
  }

  async function save(recipe: RecipeInput, external?: Recipe) {
    const created = await api<Recipe>('/recipes', 'POST', recipe);
    setSaved((existing) => [...(existing ?? []).filter(({ id }) => id !== created.id), created]);
    if (external) setResults((existing) => existing?.map((result) => result === external ? created : result));
    action.setNotice(`Saved ${created.name}.`);
  }

  async function savePreview(recipe: RecipeInput) {
    await save(recipe);
    submittedSearch.current = undefined;
    setResults(undefined);
    setSearchWarning('');
  }

  function searchRecipes(term: string) {
    setSearch(term);
    void action.run(async () => {
      setSearchRefreshError('');
      setSearchWarning('');
      submittedSearch.current = undefined;
      setResults(undefined);
      const query = term.trim();
      const found = await findRecipes(query);
      submittedSearch.current = { query };
      setResults(found.recipes);
      setSearchWarning(found.warning ?? '');
    });
  }

  function customRecipe(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const fields = new FormData(form);
    void action.run(async () => {
      await save({
        name: String(fields.get('name')).trim(),
        ingredients: String(fields.get('ingredients')).split(/[,\n]/).map((value) => value.trim()).filter(Boolean),
      });
      form.reset();
    });
  }

  function recipeCard(recipe: Recipe, index: number) {
    const id = recipe.id;
    const url = httpsRecipeUrl(recipe.url);
    return <article className="panel recipe-card" key={id ?? `external-${index}`} aria-label={recipe.name}>
      <p className="eyebrow">{recipe.source}</p><h3>{recipe.name}</h3>
      <Ingredients recipe={recipe} />
      <RecipeDetails recipe={recipe} />
      <div className="actions">
        {url && <a href={url} target="_blank" rel="noopener noreferrer">View recipe</a>}
        <button aria-label={`Shop missing ingredients for ${recipe.name}`} onClick={() => setShoppingRecipe(recipe)}>Shop Missing</button>
        {id == null ? <button disabled={action.busy} onClick={() => void action.run(() => save({
          name: recipe.name, source: recipe.source, url: recipe.url, ingredients: recipe.ingredients,
          servings: recipe.servings, instructions: recipe.instructions,
        }, recipe))}>Save recipe</button> : <>
          <button className="secondary" disabled={action.busy} onClick={() => void action.run(async () => {
            action.setNotice(showAdded(await api<Added>(`/recipes/${id}/add-missing-to-grocery`, 'POST')));
            await refreshLists();
          })}>Add missing to grocery</button>
          <button className="secondary" disabled={action.busy} onClick={() => onSchedule(id)}>Schedule</button>
          <button className="quiet danger" disabled={action.busy} onClick={() => void action.run(async () => {
            const plans = await api<MealPlan[]>('/meal-plans');
            const count = plans.filter((plan) => plan.recipe.id === id).length;
            const scheduled = `${count} scheduled ${count === 1 ? 'meal' : 'meals'}`;
            if (count && !window.confirm(`Delete "${recipe.name}"? This will also remove ${scheduled}.`)) return;
            await api('/recipes/' + id, 'DELETE');
            setSaved((existing) => existing?.filter((entry) => entry.id !== id));
            setResults((existing) => existing?.filter((entry) => entry.id !== id));
            action.setNotice(count ? `Removed ${recipe.name} and ${scheduled}.` : `Removed ${recipe.name}.`);
          })}>Delete recipe</button>
        </>}
      </div>
    </article>;
  }

  const visible = results ?? saved;
  return <>
    <div className="page-heading"><p className="eyebrow">COOK WITH WHAT YOU HAVE</p><h1>Recipes &amp; Suggestions</h1>
      <p>Find a dinner idea, see what the pantry already covers, and shop only for what’s missing.</p></div>
    <Feedback error={action.error || loadError} notice={action.notice} />
    <Feedback error={searchRefreshError} notice={searchWarning} />
    <RecipePhotoScanner isActive={isActive} onSave={savePreview} onOpenAiSettings={onOpenAiSettings} />
    <section className="panel"><h2>AI Meal Suggestions</h2>
      <label>Preferences <input value={preferences} maxLength={1000} placeholder="e.g. quick vegetarian dinners" onChange={(event) => setPreferences(event.target.value)} /></label>
      <div className="actions">
        <button disabled={action.busy} onClick={() => requestSuggestions('meals')}>Suggest meals</button>
        <button className="secondary" disabled={action.busy} onClick={() => requestSuggestions('searches')}>Suggest search terms</button>
      </div>
      {suggesting && <p className="notice" role="status">
        {suggesting === 'meals' ? 'Generating meal suggestions…' : 'Generating search suggestions…'} The local model can take a minute or two.
      </p>}
      {!!terms.length && <div className="actions">{terms.map((term) => <button className="secondary" key={term} disabled={action.busy}
        onClick={() => searchRecipes(term)}>{term}</button>)}</div>}
      {suggestions.map((meal, index) => <article className="list-row" key={index} aria-label={meal.name}>
        <div><h3>{meal.name}</h3><p>{meal.ingredients.join(', ')}</p>{meal.reason && <p className="muted">{meal.reason}</p>}</div>
        <button className="secondary" disabled={action.busy} onClick={() => void action.run(async () => {
          await save({ name: meal.name, ingredients: meal.ingredients, source: 'AI suggestion' });
          setSuggestions((previous) => previous.filter((entry) => entry !== meal));
        })}>Save as recipe</button>
      </article>)}
    </section>
    <div className="recipe-tools">
      <RecipeUrlImport isActive={isActive} onSave={savePreview} />
      <form className="panel stack" onSubmit={(event) => { event.preventDefault(); searchRecipes(search); }}>
        <h2>Recipe search</h2>
        <label>Search recipes<input type="search" value={search} maxLength={200} onChange={(event) => setSearch(event.target.value)} /></label>
        <div className="actions"><button disabled={action.busy}>Search</button>
          {results && <button type="button" className="quiet" onClick={() => {
            submittedSearch.current = undefined;
            setResults(undefined);
            setSearchWarning('');
            setSearch('');
          }}>Show saved</button>}</div>
      </form>
      <form className="panel stack" onSubmit={customRecipe}>
        <h2>Create a recipe</h2>
        <label>Recipe name<input name="name" maxLength={200} required /></label>
        <label>Ingredients<textarea name="ingredients" placeholder="Separate with commas or new lines" rows={2} /></label>
        <div className="actions"><button disabled={action.busy}>Save custom recipe</button></div>
      </form>
    </div>
    <section aria-labelledby="recipes-title">
      <div className="section-heading"><h2 id="recipes-title">{results ? 'Search results' : 'Saved recipes'}</h2></div>
      {!visible && !loadError && <p role="status">Loading recipes…</p>}
      {visible?.length === 0 && <p className="empty">{results ? 'No matching recipes found.' : 'No recipes saved yet.'}</p>}
      <div className="recipe-grid">{visible?.map(recipeCard)}</div>
    </section>
    {isActive && shoppingRecipe && <ShopMissing recipe={shoppingRecipe} refreshLists={refreshLists} onDismiss={() => setShoppingRecipe(undefined)} />}
  </>;
}

const dateFormat = new Intl.DateTimeFormat('en-US', { dateStyle: 'long', timeZone: 'UTC' });

export function Meals({ refreshLists, recipeId }: { refreshLists: RefreshLists; recipeId?: number }) {
  const [plans, setPlans] = useState<MealPlan[]>();
  const [recipes, setRecipes] = useState<Recipe[]>();
  const [loadError, setLoadError] = useState('');
  const [selected, setSelected] = useState(String(recipeId ?? ''));
  const action = useAction();
  useEffect(() => {
    let active = true;
    Promise.all([api<MealPlan[]>('/meal-plans'), api<Recipe[]>('/recipes')]).then(([meals, saved]) => {
      if (active) { setPlans(meals); setRecipes(saved); }
    }).catch((error) => { if (active) setLoadError(errorMessage(error)); });
    return () => { active = false; };
  }, []);

  function schedule(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selected) return;
    const form = event.currentTarget;
    const date = String(new FormData(form).get('date'));
    void action.run(async () => {
      const meal = await api<MealPlan>('/meal-plans', 'POST', { recipe_id: Number(selected), scheduled_date: date });
      setPlans((current) => [...(current ?? []), meal]);
      form.reset();
      action.setNotice(`Scheduled ${meal.recipe.name}.`);
    });
  }

  const days = new Map<string, MealPlan[]>();
  for (const plan of plans ?? []) days.set(plan.scheduled_date, [...(days.get(plan.scheduled_date) ?? []), plan]);
  return <>
    <div className="page-heading"><p className="eyebrow">DINNER, SORTED</p><h1>Meal Planner</h1><p>Give your saved recipes a place on the calendar.</p></div>
    <Feedback error={action.error || loadError} notice={action.notice} />
    <section className="panel">
      <div className="section-heading"><h2>Schedule a meal</h2><a href="/api/meal-plans/export.ics" download>Export .ics</a></div>
      {recipes?.length === 0 ? <p className="muted">Save a recipe before scheduling a meal.</p> : <form className="form-grid" onSubmit={schedule}>
        <label>Saved recipe<select required value={selected} onChange={(event) => setSelected(event.target.value)} disabled={!recipes}>
          <option value="">Choose a recipe</option>{recipes?.map(({ id, name }) => <option key={id} value={id ?? ''}>{name}</option>)}
        </select></label>
        <label>Scheduled date<input type="date" name="date" required /></label>
        <div className="actions"><button disabled={action.busy || !recipes}>Schedule meal</button></div>
      </form>}
    </section>
    {!plans && !loadError && <p role="status">Loading meal plan…</p>}
    {plans?.length === 0 && <p className="empty">No meals scheduled yet.</p>}
    {[...days].sort(([a], [b]) => a.localeCompare(b)).map(([date, meals]) => <section className="panel" key={date}>
      <h2><time dateTime={date}>{dateFormat.format(new Date(date))}</time></h2>
      {meals.map((meal) => <article className="list-row" key={meal.id} aria-label={meal.recipe.name}>
        <div><h3>{meal.recipe.name}</h3><Ingredients recipe={meal.recipe} /><RecipeDetails recipe={meal.recipe} /></div>
        <div className="actions">
          <button className="secondary" disabled={action.busy} onClick={() => void action.run(async () => {
            action.setNotice(showAdded(await api<Added>(`/meal-plans/${meal.id}/add-missing-to-grocery`, 'POST')));
            await refreshLists();
          })}>Add missing to grocery</button>
          <button className="danger quiet" disabled={action.busy} onClick={() => void action.run(async () => {
            await api('/meal-plans/' + meal.id, 'DELETE');
            setPlans((current) => current?.filter(({ id }) => id !== meal.id));
          })}>Delete meal</button>
        </div>
      </article>)}
    </section>)}
  </>;
}
