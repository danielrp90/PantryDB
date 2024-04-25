from allrecipes import AllRecipes
import re
from Utility import Utilities

class RecipeSearcher:
    def __init__(self):
        self.ar = AllRecipes()
        self.remove_strings = Utilities().get_config("AllRecipes","remove_strings")

    def search_recipes(self, query):
        return self.ar.search(query)

    def get_ingredients(self, recipe_url):
        recipe = self.ar.get(recipe_url)
        ingredients = recipe['ingredients']
        return ingredients

    def format_ingredient_list(self, ingredients):
        remove_words = self.remove_strings.replace(" ","").split(",")
        formatted_ingredients = []
        for ingredient in ingredients:
            ingredient = re.sub(r'\d+', '', ingredient)  # Remove numbers
            ingredient = re.sub(r'[^a-zA-Z\s]', '', ingredient)  # Remove special characters
            words = ingredient.split()
            words = [word for word in words if word.lower() not in remove_words]
            split_on_and = ' '.join(words).split(' and ')
            for split_word in split_on_and:
                formatted_ingredients.append(split_word.strip())
        return formatted_ingredients

    def search_and_get_ingredients(self, query, num_results=5):
        search_results = self.search_recipes(query)
        search_results.sort(key=lambda x: x['rate'], reverse=True)  # Sort by rating in descending order
        recipe_dict = {}
        for i in range(num_results):
            recipe_url = search_results[i]['url']
            title = search_results[i]['name']
            ingredients = self.get_ingredients(recipe_url)
            formatted_ingredients = self.format_ingredient_list(ingredients)
            recipe_dict[title] = {'url': recipe_url, 'ingredients': formatted_ingredients}
        return recipe_dict

if __name__ == "__main__":
    searcher = RecipeSearcher()
    query = "ranch Chuck Roast"
    recipe_dict = searcher.search_and_get_ingredients(query)
    print(recipe_dict)